#!/usr/bin/env python3
"""Copy office-hours CCTV recordings from a CP PLUS NVR to S3. Only ever reads from the NVR.

backup.py            back up the last DAYS_BACK days (skips files already in S3)
backup.py --date 2026-12-24 [--cameras 2,3]
                     back up one day by hand; --date also takes "today" or "yesterday"
backup.py --list     show what would be backed up; does not touch S3
backup.py --probe    download one full recording, discard it, report size and speed
"""
import argparse, datetime as dt, getpass, hashlib, http.client, re, ssl, sys, time
import urllib.error, urllib.request
from collections import defaultdict
from urllib.parse import quote
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import ctypes, msvcrt

DEFAULTS = {"TIMEZONE": "Asia/Kolkata", "START": "09:00", "END": "18:00", "DAYS_BACK": "3",
            "RATE_MBPS": "40", "STORAGE_CLASS": "STANDARD"}
TRIES = 3
RETRY_WAIT = 30  # seconds
EDGE = dt.timedelta(seconds=60)  # files start up to ~7 s late; ignore slivers of the hour before/after
MAX_GAP = dt.timedelta(minutes=10)


class AuthError(Exception):
    """Login refused. Never retried, so a wrong password cannot lock the NVR account."""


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


def lock_or_exit(path):
    """Only one backup at a time. Keep the returned file open; the lock ends with the process."""
    f = open(path) if fcntl else open(path + ".lock", "a")
    try:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        sys.exit("Another backup is still running")
    return f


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
            ok = self.text(f"{base}findFile{obj}&condition.Channel={cam}"
                           f"&condition.StartTime={quote(str(start))}&condition.EndTime={quote(str(end))}")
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
    return (f"cam{f['cam']:02d}/{f['start']:%Y-%m-%d}/{f['start']:%H.%M.%S}-{f['end']:%H.%M.%S}"
            f".{f['path'].rsplit('.', 1)[-1]}")


class Stream:
    """File-like NVR download: caps speed, and raises unless exactly `size` bytes arrive.

    Raising makes boto3 abort the upload, so a cut-off recording never appears in S3.
    """
    def __init__(self, resp, size, mbps):
        self.resp, self.size, self.rate = resp, size, mbps * 1e6 / 8
        self.got, self.t0 = 0, time.monotonic()

    def read(self, n=-1):
        buf = bytearray()
        while n < 0 or len(buf) < n:
            chunk = self.resp.read(262144 if n < 0 else min(262144, n - len(buf)))
            if not chunk:
                if self.got != self.size:
                    raise OSError(f"NVR sent {self.got} bytes, expected {self.size}")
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
            time.sleep(RETRY_WAIT * attempt)


def s3_sizes(s3, bucket, prefix):
    # A camera-day is ~9 files, far below the 1000 returned by one call.
    r = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
    return {o["Key"]: o["Size"] for o in r.get("Contents", [])}


def upload(nvr, s3, cfg, f):
    key, t = s3_key(f), time.monotonic()
    with nvr.open("/cgi-bin/RPC_Loadfile" + f["path"]) as resp:
        s3.upload_fileobj(Stream(resp, f["size"], float(cfg["RATE_MBPS"])), cfg["S3_BUCKET"], key,
                          ExtraArgs={"StorageClass": cfg["STORAGE_CLASS"]})
    if s3_sizes(s3, cfg["S3_BUCKET"], key).get(key) != f["size"]:
        raise OSError(f"{key}: size in S3 does not match the NVR")
    secs = time.monotonic() - t
    log(f"uploaded {key} {f['size'] / 1e6:.0f} MB at {f['size'] * 8 / 1e6 / secs:.0f} Mbps")


def windows(cfg, today, day=None):
    """(start, end) for the chosen day, or each recent past day, oldest first (the NVR overwrites those first)."""
    at = lambda day, key: dt.datetime.combine(day, dt.time.fromisoformat(cfg[key]))
    days = [day] if day else [today - dt.timedelta(days=n) for n in range(int(cfg["DAYS_BACK"]), 0, -1)]
    return [(at(d, "START"), at(d, "END")) for d in days]


def backup(nvr, s3, cfg, now, day=None):
    """Returns a list of problems; empty means every file is safely in S3."""
    problems = []
    wins = windows(cfg, now.date(), day)
    settled = now - dt.timedelta(minutes=5)  # skip the file still being recorded
    for start, end in wins:
        for cam in cfg["CAMERAS"]:
            name = f"camera {cam} {start:%Y-%m-%d}"
            try:
                files = in_window(retry(name, lambda: nvr.files(cam, start, end)), start, end)
                have = s3_sizes(s3, cfg["S3_BUCKET"], f"cam{cam:02d}/{start:%Y-%m-%d}/")
            except AuthError:
                raise
            except Exception as e:
                problems.append(f"{name}: {e}")
                continue
            gap = missing_time(files, start, end)
            files = [f for f in files if f["end"] <= settled]
            if gap > MAX_GAP and end <= settled and (start, end) == wins[-1]:  # report a gap once, not three nights running
                problems.append(f"{name}: NVR has no recording for {gap} of the window")
            for f in files:
                if have.get(s3_key(f)) == f["size"]:
                    continue
                try:
                    retry(s3_key(f), lambda: upload(nvr, s3, cfg, f))
                except AuthError:
                    raise
                except Exception as e:
                    problems.append(f"{s3_key(f)}: {e}")
    return problems


def show(nvr, cfg, today, day, probe):
    total = 0
    for start, end in windows(cfg, today, day)[-1:]:
        for cam in cfg["CAMERAS"]:
            files = in_window(nvr.files(cam, start, end), start, end)
            size = sum(f["size"] for f in files)
            total += size
            print(f"camera {cam:2d} {start:%Y-%m-%d}: {len(files)} files, {size / 1e9:.2f} GB, "
                  f"missing {missing_time(files, start, end)}")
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
    args = ap.parse_args()
    cfg = load_config(args.config)
    now = dt.datetime.now(ZoneInfo(cfg["TIMEZONE"])).replace(tzinfo=None)
    day = parse_day(args.date, now.date()) if args.date else None
    if args.cameras:
        cfg["CAMERAS"] = parse_cameras(args.cameras) or sys.exit("No cameras given")
    password = cfg.get("NVR_PASS") or (getpass.getpass("NVR password: ") if sys.stdin.isatty() else "")
    if not password:
        sys.exit(f"Set NVR_PASS in {args.config}")
    nvr = NVR(cfg["NVR_URL"], cfg["NVR_USER"], password, cfg.get("NVR_CERT_SHA256", ""))

    if args.list or args.probe:
        try:
            return show(nvr, cfg, now.date(), day, args.probe)
        except (AuthError, OSError, RuntimeError) as e:
            sys.exit(f"FAILED: {e}")

    for key in ("S3_BUCKET", "AWS_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        if not cfg.get(key):
            sys.exit(f"Set {key} in {args.config}")
    lock = lock_or_exit(args.config)  # noqa: F841 - held until exit
    if not fcntl:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # no idle sleep while uploading

    import boto3  # only needed here, so --list and --probe run on plain Python
    aws = boto3.Session(cfg["AWS_ACCESS_KEY_ID"], cfg["AWS_SECRET_ACCESS_KEY"], region_name=cfg["AWS_REGION"])
    try:
        retry("connect to NVR", lambda: nvr.text("/cgi-bin/global.cgi?action=getCurrentTime"))
        problems = backup(nvr, aws.client("s3"), cfg, now, day)
    except Exception as e:
        problems = [f"Backup stopped: {e}"]
    if not problems:
        return log("backup complete")
    for p in problems:
        log(f"PROBLEM {p}")
    if cfg.get("SNS_TOPIC_ARN"):
        try:
            aws.client("sns").publish(TopicArn=cfg["SNS_TOPIC_ARN"], Subject="CCTV backup needs attention",
                                      Message="\n".join(problems)[:200000])
        except Exception as e:
            log(f"could not send alert: {e}")
    sys.exit(1)


if __name__ == "__main__":
    main()
