#!/usr/bin/env python3
"""Copy office-hours CCTV recordings from a CP PLUS NVR to Backblaze B2 as .mp4. Only ever reads from the NVR.

backup.py            back up the last DAYS_BACK days (skips files already in Backblaze)
backup.py --date 2026-12-24 [--cameras 2,3]
                     back up one day by hand; --date also takes "today" or "yesterday"
backup.py --list     show what would be backed up; does not touch Backblaze
backup.py --probe    download one full recording, discard it, report size and speed
backup.py --queue DIR            upload what is waiting in DIR, one after another, until it is empty
backup.py --queue DIR --auto     upload what is new today and in the last DAYS_BACK days, then do DIR. Made to be started
                     every 30 minutes: does nothing if a backup is running, and logs only uploads and problems
Add --status FILE to keep FILE updated with the progress; creating FILE.stop then stops the run (used by gui.py).
"""
import argparse, datetime as dt, getpass, glob, hashlib, http.client, json, os, re, shutil, ssl, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from zoneinfo import ZoneInfo

import convert

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import ctypes, msvcrt

DEFAULTS = {"TIMEZONE": "Asia/Kolkata", "START": "09:00", "END": "18:00", "DAYS_BACK": "3",
            "RATE_MBPS": "40"}
TRIES = 3
RETRY_WAIT = 30  # seconds
REFUSED_WAIT = 24 * 3600  # after a refused login, --auto leaves the NVR alone this long, or until .env changes
EDGE = dt.timedelta(seconds=60)  # files start up to ~7 s late; ignore slivers of the hour before/after
MAX_GAP = dt.timedelta(minutes=10)


class AuthError(Exception):
    """Login refused. Never retried, so a wrong password cannot lock the NVR account."""


class Stopped(BaseException):
    """The user pressed Stop. Not an Exception, so nothing retries it or records it as a problem."""


STOP = threading.Event()
STATUS = {"state": "starting"}  # what --status writes; "upload" and "download" hold (name, Stream)


STATUS_LOCK = threading.Lock()


def write_status(path):
    out = {**STATUS, "updated": time.time()}
    for key in ("upload", "download"):
        if out.get(key):
            name, s = out[key]
            out[key] = {"name": name, "done": s.got, "size": s.size, "mbps": s.got * 8e-6 / max(time.monotonic() - s.t0, 1)}
    try:
        with STATUS_LOCK:
            with open(path + ".tmp", "w") as f:
                json.dump(out, f)
            os.replace(path + ".tmp", path)
    except OSError:
        pass  # the window is reading it this very moment (Windows); the next second is soon enough


def report_status(path):
    """Until the process ends, write the status every second and watch for a stop request."""
    try:
        os.remove(path + ".stop")
    except FileNotFoundError:
        pass

    def loop():
        while True:
            if not STOP.is_set() and os.path.exists(path + ".stop"):
                STOP.set()
                STATUS["state"] = "stopping"
            write_status(path)
            time.sleep(1)
    threading.Thread(target=loop, daemon=True).start()


def log(msg):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def parse_cameras(text):
    try:
        cams = sorted({int(c) for c in text.split(",") if c.strip()})
    except ValueError:
        cams = [0]
    if cams and cams[0] < 1:
        sys.exit("Cameras must be numbers separated by commas, e.g. 1,2,5")
    return cams


def parse_day(text, today):
    try:
        day = {"today": today, "yesterday": today - dt.timedelta(days=1)}.get(text) or dt.date.fromisoformat(text)
    except ValueError:
        sys.exit(f"{text!r} is not a date like 2026-12-24")
    if day > today:
        sys.exit(f"{day} is in the future")
    return day


def spans(cfg, cam):
    """The times to back up for one camera, [(start, end)]: HOURS_<camera>, else HOURS, else START-END."""
    text = cfg.get(f"HOURS_{cam}") or cfg.get("HOURS") or f"{cfg['START']}-{cfg['END']}"
    try:
        found = sorted(tuple(dt.time.fromisoformat(t.strip()) for t in part.split("-")) for part in text.split(","))
        if all(len(s) == 2 and s[0] < s[1] for s in found):
            return found
    except ValueError:
        pass
    sys.exit(f"Hours of camera {cam}: {text!r} is not like 09:00-13:00,14:00-18:00")


def clock_hours(cfg, cam):
    """Which of the NVR's one-hour files that means: 08:00-09:30 -> [8, 9]"""
    return sorted({h for a, b in spans(cfg, cam) for h in range(a.hour, b.hour + (b.minute > 0))})


def lock_or_exit(path, quiet=False):
    """Only one backup at a time. Keep the returned file open; the lock ends with the process."""
    f = open(path) if fcntl else open(path + ".lock", "a")
    try:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        sys.exit(0 if quiet else "Another backup is still running")
    return f


def refused_lately(config):
    try:
        t = os.path.getmtime(config + ".refused")
    except FileNotFoundError:
        return False
    return t >= os.path.getmtime(config) and time.time() - t < REFUSED_WAIT


def nvr_time(nvr):
    """The recorder's clock, not this computer's: it lists the hour being recorded as a file that ends now."""
    text = nvr.text("/cgi-bin/global.cgi?action=getCurrentTime")
    m = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", text)
    if not m:
        raise RuntimeError(f"the NVR did not tell its time: {text[:80]!r}")
    return dt.datetime.fromisoformat(m[0])


def add_job(folder, day, cams):
    """Queue one upload: a small file each, so the window and a running backup never overwrite each other's changes."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{time.time_ns()}.json")
    with open(path + ".tmp", "w") as f:
        json.dump({"date": str(day), "cameras": cams}, f)
    os.rename(path + ".tmp", path)


def jobs(folder):
    """Waiting uploads, oldest first: [(path, day, cameras)]. Unreadable ones are left out."""
    found = []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(".json"):
            path = os.path.join(folder, name)
            try:
                with open(path) as f:
                    j = json.load(f)
                found.append((path, dt.date.fromisoformat(j["date"]), [int(c) for c in j["cameras"]]))
            except (OSError, ValueError, KeyError, TypeError):
                pass
    return found


def work(first, folder):
    """Yield (day, cameras) to upload: `first`, then whatever is waiting, including what is added meanwhile."""
    yield from first
    while folder and (waiting := jobs(folder)):
        path, day, cams = waiting[0]
        os.remove(path)
        yield day, cams


def load_config(path):
    """KEY=VALUE lines. Values are literal (no quoting), so any password works as typed."""
    cfg = dict(DEFAULTS)
    with open(path, encoding="utf-8-sig") as f:  # Notepad may add a BOM
        for line in f:
            line = line.rstrip("\r\n")
            if line.strip() and not line.lstrip().startswith("#"):
                key, sep, value = line.partition("=")
                if not sep:
                    sys.exit(f"{path}: a line has no '='")
                if value or key.strip() not in cfg:
                    cfg[key.strip()] = value
    cfg["CAMERAS"] = parse_cameras(cfg.get("CAMERAS", ""))
    if not cfg["CAMERAS"]:
        sys.exit(f"Set CAMERAS in {path}, e.g. CAMERAS=1,2,5")
    if cfg.get("START_DATE"):
        try:
            cfg["START_DATE"] = str(dt.date.fromisoformat(cfg["START_DATE"].strip()))
        except ValueError:
            sys.exit(f"{path}: START_DATE must be a date like 2026-12-12")
    for cam in cfg["CAMERAS"]:
        spans(cfg, cam)  # a mistake stops every run at once, not halfway
    for key in ("NVR_URL", "NVR_USER"):
        if not cfg.get(key):
            sys.exit(f"Set {key} in {path}")
    return cfg


class DigestOnce(urllib.request.HTTPDigestAuthHandler):
    # The stdlib handler retries a rejected password several times; that could lock the account.
    def http_error_401(self, req, fp, code, msg, headers):
        if req.has_header("Authorization"):
            raise AuthError("NVR refused the username or password")
        return super().http_error_401(req, fp, code, msg, headers)


def pinned_https(fingerprint):
    """HTTPS that accepts only the NVR's own self-signed certificate."""
    want = fingerprint.replace(":", "").lower()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # replaced by the fingerprint check below

    class Conn(http.client.HTTPSConnection):
        def connect(self):
            super().connect()
            if hashlib.sha256(self.sock.getpeercert(True)).hexdigest() != want:
                self.close()
                raise AuthError("NVR certificate does not match NVR_CERT_SHA256; password not sent")

    class Handler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Conn, req, context=ctx)

    return Handler()


class NVR:
    def __init__(self, url, user, password, fingerprint=""):
        self.url = url.rstrip("/")
        if self.url.startswith("https") and not fingerprint:
            sys.exit("Set NVR_CERT_SHA256 (see README)")
        pw = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        pw.add_password(None, self.url, user, password)
        handlers = [urllib.request.ProxyHandler({}), DigestOnce(pw)]
        if fingerprint:
            handlers.append(pinned_https(fingerprint))
        self.opener = urllib.request.build_opener(*handlers)

    def open(self, path):
        return self.opener.open(self.url + path, timeout=60)

    def text(self, path):
        with self.open(path) as r:
            return r.read().decode("utf-8", "replace").replace("\r", "")

    def files(self, cam, start, end):
        """Main-stream recordings of one camera touching start..end, oldest first."""
        base = "/cgi-bin/mediaFileFind.cgi?action="
        m = re.search(r"^result=(\d+)", self.text(base + "factory.create"), re.M)
        if not m:
            raise RuntimeError("NVR did not open a search session")
        obj, found = f"&object={m[1]}", []
        try:
            try:
                ok = self.text(f"{base}findFile{obj}&condition.Channel={cam}"
                               f"&condition.StartTime={quote(str(start))}&condition.EndTime={quote(str(end))}")
            except urllib.error.HTTPError as e:
                if e.code != 400:  # 400 is how the NVR says it holds nothing for that time
                    raise
                ok = ""
            while ok.strip() == "OK":
                page = self.text(f"{base}findNextFile{obj}&count=100")
                items = defaultdict(dict)
                for i, key, value in re.findall(r"^items\[(\d+)\]\.(\w+)=(.*)$", page, re.M):
                    items[i][key] = value
                found += items.values()
                if len(items) < 100:
                    break
        finally:
            for action in ("close", "destroy"):
                try:
                    self.text(base + action + obj)
                except (OSError, http.client.HTTPException):
                    pass  # sessions expire by themselves; do not hide the real result
        return sorted(({"cam": cam, "path": f["FilePath"], "size": int(f["Length"]),
                        "start": dt.datetime.fromisoformat(f["StartTime"]),
                        "end": dt.datetime.fromisoformat(f["EndTime"])}
                       for f in found
                       if f.get("VideoStream", "Main") == "Main" and not f["FilePath"].endswith(".jpg")),
                      key=lambda f: f["start"])


def in_window(files, start, end):
    return [f for f in files if min(f["end"], end) - max(f["start"], start) > EDGE]


def missing_time(files, start, end):
    gap, at = dt.timedelta(), start
    for f in files:  # sorted by start
        gap += max(f["start"] - at, dt.timedelta())
        at = max(at, f["end"])
    return gap + max(end - at, dt.timedelta())


def s3_key(f):
    return (f"cam{f['cam']:02d}/{f['start']:%Y-%m-%d}/{f['start']:%H.%M.%S}-{f['end']:%H.%M.%S}.mp4")


class Stream:
    """File-like reader: caps speed, and raises unless exactly `size` bytes arrive."""
    def __init__(self, resp, size, mbps):
        self.resp, self.size, self.rate = resp, size, mbps * 1e6 / 8
        self.got, self.t0 = 0, time.monotonic()

    def read(self, n=-1):
        buf = bytearray()
        while n < 0 or len(buf) < n:
            if STOP.is_set():
                raise Stopped
            chunk = self.resp.read(262144 if n < 0 else min(262144, n - len(buf)))
            if not chunk:
                if self.got != self.size:
                    raise OSError(f"got {self.got} bytes, expected {self.size}")
                break
            buf += chunk
            self.got += len(chunk)
            if self.rate:
                time.sleep(max(0, self.got / self.rate - (time.monotonic() - self.t0)))
        return bytes(buf)


def retry(what, fn):
    for attempt in range(1, TRIES + 1):
        try:
            return fn()
        except AuthError:
            raise
        except Exception as e:
            log(f"{what}: attempt {attempt}/{TRIES} failed: {e}")
            if attempt == TRIES:
                raise
            if STOP.wait(RETRY_WAIT * attempt):
                raise Stopped


def storage(cfg):
    """Client for Backblaze B2, which speaks the same protocol as Amazon S3."""
    m = re.fullmatch(r"(?:https://)?(s3\.([a-z0-9-]+)\.backblazeb2\.com)/?", cfg.get("B2_ENDPOINT", "").strip())
    if not m:
        sys.exit("Set B2_ENDPOINT to the bucket's Endpoint, like s3.eu-central-003.backblazeb2.com")
    for key in ("B2_KEY_ID", "B2_APPLICATION_KEY", "B2_BUCKET"):
        if not cfg.get(key):
            sys.exit(f"Set {key} in the .env file")
    import boto3  # only needed here, so --list and --probe run on plain Python
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=f"https://{m[1]}", region_name=m[2], aws_access_key_id=cfg["B2_KEY_ID"],
                        aws_secret_access_key=cfg["B2_APPLICATION_KEY"],
                        # B2 can refuse the checksum headers boto3 adds by default, and sometimes asks to try again (503)
                        config=Config(request_checksum_calculation="when_required", response_checksum_validation="when_required",
                                      retries={"mode": "standard", "max_attempts": 8}))


def s3_sizes(s3, bucket, prefix):
    # A camera-day is ~9 files, far below the 1000 returned by one call.
    r = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
    return {o["Key"]: o["Size"] for o in r.get("Contents", [])}


def fetch(nvr, f, work):
    """Download one recording into the work folder and convert it. Returns (file, key in the bucket, problem or None)."""
    key = s3_key(f)
    mp4 = os.path.join(work, key.replace("/", "_"))
    cpv = mp4[:-4] + ".cpv"

    def download():
        with nvr.open("/cgi-bin/RPC_Loadfile" + f["path"]) as resp, open(cpv, "wb") as out:
            s = Stream(resp, f["size"], 0)
            STATUS["download"] = key, s
            shutil.copyfileobj(s, out, 1 << 20)

    try:
        retry(f"download {key}", download)
    except BaseException:
        remove(cpv)
        raise
    finally:
        STATUS["download"] = None
    try:
        secs = convert.convert(cpv, mp4)
    except (OSError, RuntimeError) as e:  # keep the footage: store the original instead
        remove(mp4)
        return cpv, key[:-4] + ".cpv", f"{key}: {e}; stored the original .cpv instead"
    remove(cpv)
    want = (f["end"] - f["start"]).total_seconds()
    return mp4, key, f"{key}: video is {secs:.0f} s long, expected {want:.0f} s" if abs(secs - want) > 60 else None


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def upload(s3, cfg, path, key):
    size, t = os.path.getsize(path), time.monotonic()
    camera, day, name = key.split("/")
    extra = {"ContentType": "video/mp4" if key.endswith(".mp4") else "application/octet-stream",
             # the name a browser saves it under; does not stop the web viewer from playing it
             "ContentDisposition": f'attachment; filename="{camera}_{day}_{name}"'}
    with open(path, "rb") as src:
        s = Stream(src, size, float(cfg["RATE_MBPS"]))
        STATUS["upload"] = key, s
        try:
            s3.upload_fileobj(s, cfg["B2_BUCKET"], key, ExtraArgs=extra)
        finally:
            STATUS["upload"] = None
    if s3_sizes(s3, cfg["B2_BUCKET"], key).get(key) != size:
        raise OSError(f"{key}: size in Backblaze does not match")
    secs = time.monotonic() - t
    log(f"uploaded {key} {size / 1e6:.0f} MB at {size * 8 / 1e6 / secs:.0f} Mbps")


def transfer(nvr, s3, cfg, todo):
    """Upload the recordings in order, downloading the next one meanwhile. Returns a list of problems."""
    problems = []
    # A run that was killed, or cut off by a restart, leaves gigabytes behind: remove them first. The lock keeps other runs out.
    work = os.path.join(cfg.get("WORK_DIR") or tempfile.gettempdir(), "cctv-backup-work")
    for old in glob.glob(glob.escape(work) + "*"):
        shutil.rmtree(old, ignore_errors=True)
    if os.path.lexists(work):  # Windows will not let this run delete it: never mind, use a new name
        work += f"-{time.time_ns()}"
    # 0o700 matters in a shared /tmp. On Windows it locks out other runs of the same user; the temp folder is private anyway
    os.mkdir(work, 0o700 if fcntl else 0o777)
    try:
        with ThreadPoolExecutor(1) as pool:
            following = None
            for i, f in enumerate(todo):
                STATUS.update(state="running", file=i + 1, files=len(todo))
                current = following or pool.submit(fetch, nvr, f, work)
                path = None
                try:
                    if i + 1 < len(todo):
                        # ponytail: one ahead, so at most ~3 files on disk; more if the NVR ever becomes the slow side
                        following = pool.submit(fetch, nvr, todo[i + 1], work)
                    path, key, problem = current.result()
                    if problem:
                        problems.append(problem)
                    retry(f"upload {key}", lambda: upload(s3, cfg, path, key))
                except (AuthError, Stopped):
                    if following:
                        following.cancel()
                    raise
                except Exception as e:
                    problems.append(f"{s3_key(f)}: {e}")
                finally:
                    if path:
                        remove(path)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return problems


def past_days(cfg, today):
    """Oldest first: the NVR overwrites those first. Nothing before START_DATE, if that is set."""
    days = [today - dt.timedelta(days=n) for n in range(int(cfg["DAYS_BACK"]), 0, -1)]
    return [d for d in days if str(d) >= cfg.get("START_DATE", "")]


def recordings(nvr, cfg, cam, day):
    """(files that touch the camera's hours, how much of those hours the NVR has no recording for)"""
    times = [tuple(dt.datetime.combine(day, t) for t in s) for s in spans(cfg, cam)]
    found = nvr.files(cam, times[0][0], times[-1][1])
    inside = [in_window(found, *t) for t in times]
    gap = sum((missing_time(f, *t) for f, t in zip(inside, times)), dt.timedelta())
    return [f for f in found if any(f in part for part in inside)], gap


def share_hours(s3, cfg):
    """Tell the web viewer which hours to expect."""
    hours = json.dumps({c: clock_hours(cfg, c) for c in cfg["CAMERAS"]})
    s3.put_object(Bucket=cfg["B2_BUCKET"], Key="hours.json", Body=hours.encode(), ContentType="application/json")


def backup(nvr, s3, cfg, now, day=None, done=None):
    """Returns a list of problems; empty means every file is safely in Backblaze.

    With done, a file that remembers finished camera-days, this is one of many checks a day: it includes today,
    skips what is finished, and reports missing footage once."""
    problems, todo, known = [], [], set()
    days = [day] if day else past_days(cfg, now.date())
    settled = now - dt.timedelta(minutes=5)  # skip the file still being recorded
    if done:
        days.append(now.date())
        if os.path.exists(done):
            with open(done) as f:
                known = set(f.read().splitlines())

    def remember(line):
        if done:
            with open(done, "a") as f:
                f.write(line + "\n")

    if done:
        # monthly too, because the bucket's lifecycle rule removes old files
        note = f"hours {now:%Y-%m} {[(c, clock_hours(cfg, c)) for c in cfg['CAMERAS']]}"
        if note not in known:
            try:
                share_hours(s3, cfg)
                remember(note)
            except Exception as e:  # never a reason to skip the backup
                log(f"could not tell the web viewer the hours: {e}")
    for day in days:
        for cam in cfg["CAMERAS"]:
            if STOP.is_set():
                raise Stopped
            name = f"camera {cam} {day}"
            times = spans(cfg, cam)
            seen = f"{name} {','.join(f'{a:%H:%M}-{b:%H:%M}' for a, b in times)}"  # other hours in .env: look again
            end = dt.datetime.combine(day, times[-1][1])
            if seen in known or done and dt.datetime.combine(day, times[0][0]) >= settled:
                continue
            STATUS.update(state="checking", checking=name)
            try:
                files, gap = retry(name, lambda: recordings(nvr, cfg, cam, day))
                have = s3_sizes(s3, cfg["B2_BUCKET"], f"cam{cam:02d}/{day}/")
            except AuthError:
                raise
            except Exception as e:
                problems.append(f"{name}: {e}")
                continue
            files = [f for f in files if f["end"] <= settled]
            # Backblaze shows a file only once it is completely uploaded, so being listed means done.
            # A .cpv is a failed conversion: tried again by hand only, or it would be uploaded again at every check
            new = [f for f in files if s3_key(f) not in have and not (done and s3_key(f)[:-4] + ".cpv" in have)]
            todo += new
            if end <= settled and gap > MAX_GAP:
                if f"gap {seen}" not in known if done else day == days[-1]:  # report a gap once
                    problems.append(f"{name}: NVR has no recording for {gap} of the chosen hours")
                    remember(f"gap {seen}")
            elif end <= settled and not new:
                remember(seen)
    if todo:
        log(f"{len(todo)} new recordings to upload")
    return problems + transfer(nvr, s3, cfg, todo)


def show(nvr, cfg, today, day, probe):
    total = 0
    day = day or today - dt.timedelta(days=1)
    for cam in cfg["CAMERAS"]:
        files, gap = recordings(nvr, cfg, cam, day)
        size = sum(f["size"] for f in files)
        total += size
        print(f"camera {cam:2d} {day}: {len(files)} files, {size / 1e9:.2f} GB, missing {gap}")
        if probe and files:
            f, t = files[0], time.monotonic()
            print(f"downloading {f['path']} ({f['size'] / 1e6:.0f} MB)...", flush=True)
            with nvr.open("/cgi-bin/RPC_Loadfile" + f["path"]) as r:
                s = Stream(r, f["size"], 0)
                try:
                    while s.read(50_000_000):
                        print(f"  {s.got / 1e6:.0f} MB after {time.monotonic() - t:.0f} s", flush=True)
                except OSError as e:
                    raise OSError(f"{e} (after {s.got / 1e6:.0f} MB, {time.monotonic() - t:.0f} s)") from e
            secs = time.monotonic() - t
            print(f"OK: size matches, {secs:.0f} s, {f['size'] * 8 / 1e6 / secs:.0f} Mbps")
            return
    print(f"total {total / 1e9:.1f} GB")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="/etc/cctv-backup.env")
    ap.add_argument("--date")
    ap.add_argument("--cameras")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--status")
    ap.add_argument("--queue")
    ap.add_argument("--auto", action="store_true")
    args = ap.parse_args()
    cfg = load_config(args.config)
    clock = lambda: dt.datetime.now(ZoneInfo(cfg["TIMEZONE"])).replace(tzinfo=None)
    day = parse_day(args.date, clock().date()) if args.date else None
    if args.cameras:
        cfg["CAMERAS"] = parse_cameras(args.cameras) or sys.exit("No cameras given")
    password = cfg.get("NVR_PASS") or (getpass.getpass("NVR password: ") if sys.stdin.isatty() else "")
    if not password:
        sys.exit(f"Set NVR_PASS in {args.config}")
    nvr = NVR(cfg["NVR_URL"], cfg["NVR_USER"], password, cfg.get("NVR_CERT_SHA256", ""))

    if args.list or args.probe:
        try:
            return show(nvr, cfg, clock().date(), day, args.probe)
        except (AuthError, OSError, RuntimeError) as e:
            sys.exit(f"FAILED: {e}")

    refused = args.config + ".refused"
    if args.auto and refused_lately(args.config):
        return  # already reported; trying every 30 minutes could lock the NVR account
    s3 = storage(cfg)
    try:
        subprocess.run([convert.ffmpeg(), "-version"], stdin=subprocess.DEVNULL, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        sys.exit("ffmpeg is missing. On Windows run Setup.bat again; elsewhere install ffmpeg")
    lock = lock_or_exit(args.config, quiet=args.auto)  # noqa: F841 - held until exit
    if args.status:
        report_status(args.status)
    if not fcntl:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # no idle sleep while uploading

    total = 0
    first = [] if args.queue and not args.auto else [(day, cfg["CAMERAS"])]
    try:
        for day, cams in work(first, args.queue):
            name = f"{day or 'last ' + cfg['DAYS_BACK'] + ' days'}, cameras {', '.join(map(str, cams))}"
            check = args.auto and not day
            if not check:
                log(f"backup started ({name})")
            STATUS.pop("files", None)
            STATUS.update(state="checking", job="automatic backup" if check else name, checking="")
            stop = False
            try:
                now = retry("connect to NVR", lambda: nvr_time(nvr))
                remove(refused)
                problems = backup(nvr, s3, {**cfg, "CAMERAS": cams}, now, day, args.config + ".done" if check else None)
            except Exception as e:
                problems = [f"Backup stopped: {e}"]
                if isinstance(e, AuthError):
                    stop = True
                    open(refused, "w").close()
                    problems.append("Automatic backup waits a day before trying this login again. After fixing .env it continues by itself")
            for p in problems:
                log(f"PROBLEM {p}")
            if not problems and (not check or "files" in STATUS):  # a check that found nothing new stays silent
                log("backup complete")
            total += len(problems)
            if stop:
                break  # trying the next one with the same password could lock the NVR account
    except Stopped:
        STATUS["state"] = "stopped"
        log("stopped by the user; the next run continues from here")
    else:
        STATUS.update(state="problems" if total else "complete", problems=total)
    if args.status:
        write_status(args.status)
    if STATUS["state"] != "complete":
        sys.exit(1)


if __name__ == "__main__":
    main()
