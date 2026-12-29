"""Run: python3 test_backup.py   (standard library only; uses a fake NVR and a fake S3)"""
import datetime as dt, hashlib, json, os, re, shutil, struct, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlparse

import backup
from convert import dav_frames

try:
    import gui
except ImportError:  # this Python has no tkinter
    gui = None

backup.RETRY_WAIT = 0
backup.log = lambda msg: None
NOW = dt.datetime(2026, 12, 25, 0, 15)
SIZE = 300_000


def fake_convert(src, out):
    shutil.copyfile(src, out)
    return 3600.0


class FakeNVR(BaseHTTPRequestHandler):
    """Digest login like the real one, and hourly files that start 7 s late like cameras 3-16."""
    protocol_version = "HTTP/1.0"

    def log_message(self, *a): pass

    def reply(self, code, body=b"", headers=()):
        self.send_response(code)
        for h in headers: self.send_header(*h)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        srv, auth = self.server, self.headers.get("Authorization")
        if not auth:
            return self.reply(401, headers=[("WWW-Authenticate", 'Digest realm="r", qop="auth", nonce="1", opaque=""')])
        a = dict(re.findall(r'(\w+)="?([^",]+)"?', auth))
        md5 = lambda s: hashlib.md5(s.encode()).hexdigest()
        want = md5(":".join([md5('admin:r:p"a=s#s'), a["nonce"], a["nc"], a["cnonce"], "auth", md5("GET:" + self.path)]))
        if a["response"] != want or a["uri"] != self.path:
            srv.refused += 1
            return self.reply(401, headers=[("WWW-Authenticate", 'Digest realm="r", qop="auth", nonce="2"')])
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        if "RPC_Loadfile" in self.path:
            assert "[R]" in self.path, "brackets must be sent raw, as proven on the real NVR"
            srv.downloads += 1
            short = srv.cut > 0
            srv.cut -= 1
            return self.reply(200, b"x" * (SIZE - 1 if short else SIZE))
        if q["action"] == "factory.create": return self.reply(200, b"result=77\r\n")
        if q["action"] == "findFile": srv.finds, srv.day = srv.finds + 1, q["condition.StartTime"][:10]
        if q["action"] == "findFile" and srv.day in srv.gone:  # as the real NVR answers for overwritten days
            return self.reply(400, b"Error\r\nBad Request!\r\n")
        if q["action"] == "findNextFile":
            out = []
            for i, h in enumerate(h for h in range(8, 18) if h not in srv.skip):
                out += [f"items[{i}].{k}={v}" for k, v in {
                    "StartTime": f"{srv.day} {h:02d}:00:07", "EndTime": f"{srv.day} {h + 1:02d}:00:07", "Length": SIZE,
                    "FilePath": f"/mnt/dvr/{srv.day}/{h}[R][0@0][0].cpv", "VideoStream": "Main"}.items()]
            return self.reply(200, "\r\n".join(["found=9"] + out).encode())
        self.reply(200, f"result={srv.now}\r\n".encode() if q["action"] == "getCurrentTime" else b"OK\r\n")


class FakeS3:
    def __init__(self): self.objects, self.put = {}, []

    def put_object(self, Bucket, Key, Body, ContentType): self.put.append((Key, json.loads(Body)))

    def upload_fileobj(self, stream, bucket, key, ExtraArgs):
        size = 0
        while part := stream.read(100_000): size += len(part)
        self.objects[key] = size

    def list_objects_v2(self, Bucket, Prefix):
        return {"Contents": [{"Key": k, "Size": v} for k, v in self.objects.items() if k.startswith(Prefix)]}


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeNVR)
        self.srv.refused = self.srv.downloads = self.srv.cut = 0
        self.srv.skip, self.srv.now, self.srv.finds, self.srv.gone = (), NOW, 0, ()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.s3, self.cfg = FakeS3(), {**backup.DEFAULTS, "RATE_MBPS": "0", "CAMERAS": [1, 12], "B2_BUCKET": "b",
                                       "WORK_DIR": tempfile.mkdtemp()}
        patch = mock.patch("backup.convert.convert", side_effect=fake_convert)
        self.convert = patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.assertEqual(os.listdir(self.cfg["WORK_DIR"]), [], "no video may stay on the laptop")
        os.rmdir(self.cfg["WORK_DIR"])
        self.srv.shutdown()
        self.srv.server_close()

    def run_backup(self, password='p"a=s#s', now=NOW, day=None, done=None):
        nvr = backup.NVR(f"http://127.0.0.1:{self.srv.server_port}", "admin", password)
        return backup.backup(nvr, self.s3, self.cfg, now, day, done)

    def test_nine_files_per_camera_per_day_then_nothing_left(self):
        self.assertEqual(self.run_backup(), [])
        self.assertEqual(len(self.s3.objects), 9 * 2 * 3)
        self.assertIn("cam12/2026-12-24/09.00.07-10.00.07.mp4", self.s3.objects)
        self.assertFalse([k for k in self.s3.objects if "/08." in k or "2026-12-25" in k])
        self.srv.downloads = 0
        self.assertEqual(self.run_backup(), [])
        self.assertEqual(self.srv.downloads, 0)

    def test_cut_off_download_is_retried(self):
        self.srv.cut = 1
        self.assertEqual(self.run_backup(), [])
        self.assertEqual(set(self.s3.objects.values()), {SIZE})

    def test_permanently_short_file_is_reported_and_not_stored(self):
        self.srv.cut = backup.TRIES
        problems = self.run_backup()
        self.assertEqual(len(problems), 1)
        self.assertEqual(len(self.s3.objects), 53)

    def test_old_cpv_in_s3_is_uploaded_again_as_mp4(self):
        self.s3.objects["cam01/2026-12-24/09.00.07-10.00.07.cpv"] = SIZE
        self.assertEqual(self.run_backup(), [])
        self.assertIn("cam01/2026-12-24/09.00.07-10.00.07.mp4", self.s3.objects)

    def test_failed_conversion_stores_the_original(self):
        self.convert.side_effect = RuntimeError("conversion failed")
        day = dt.date(2026, 12, 24)
        self.assertEqual(len(self.run_backup(day=day)), 18)
        self.assertEqual((len(self.s3.objects), {k[-4:] for k in self.s3.objects}), (18, {".cpv"}))
        self.convert.side_effect = fake_convert  # next night: converts and stores the .mp4
        self.assertEqual(self.run_backup(day=day), [])
        self.assertEqual(len(self.s3.objects), 36)

    def test_short_video_is_stored_and_reported(self):
        self.convert.side_effect = lambda src, out: fake_convert(src, out) - 600
        self.assertEqual(len(self.run_backup(day=dt.date(2026, 12, 24))), 18)
        self.assertEqual(len(self.s3.objects), 18)

    def test_failed_upload_is_retried_then_reported(self):
        real, calls = self.s3.upload_fileobj, []
        def flaky(stream, bucket, key, ExtraArgs):
            calls.append(key)
            if "/09." in key: raise OSError("internet down")
            real(stream, bucket, key, ExtraArgs)
        self.s3.upload_fileobj = flaky
        self.assertEqual(len(self.run_backup(day=dt.date(2026, 12, 24))), 2)
        self.assertEqual((len(self.s3.objects), len(calls)), (16, 16 + 2 * backup.TRIES))

    def test_leftovers_of_a_killed_run_are_removed(self):
        os.mkdir(self.cfg["WORK_DIR"] + "/cctv-backup-work")
        open(self.cfg["WORK_DIR"] + "/cctv-backup-work/old.cpv", "w").close()
        self.assertEqual(self.run_backup(), [])

    def test_leftovers_that_cannot_be_removed_do_not_stop_the_backup(self):
        stuck = self.cfg["WORK_DIR"] + "/cctv-backup-work"
        os.mkdir(stuck)
        real = shutil.rmtree
        with mock.patch("backup.shutil.rmtree", lambda p, **kw: None if p == stuck else real(p, **kw)):
            self.assertEqual(self.run_backup(), [])
        self.assertEqual(os.listdir(self.cfg["WORK_DIR"]), ["cctv-backup-work"])
        self.assertEqual(self.run_backup(day=dt.date(2026, 12, 10)), [])  # removable again: cleaned up, checked in tearDown

    def test_wrong_password_is_tried_once(self):
        with self.assertRaises(backup.AuthError): self.run_backup("wrong")
        self.assertEqual(self.srv.refused, 1)

    def test_missing_hours_reported_once_per_camera(self):
        self.srv.skip = (12, 13)
        problems = self.run_backup()
        self.assertEqual(len(problems), 2)
        self.assertIn("2:00:0", problems[0])

    def test_manual_day_uploads_only_that_day(self):
        self.assertEqual(self.run_backup(day=dt.date(2026, 12, 10)), [])
        self.assertEqual(len(self.s3.objects), 18)
        self.assertTrue(all("/2026-12-10/" in k for k in self.s3.objects))

    def test_manual_today_skips_hours_still_recording(self):
        now = dt.datetime(2026, 12, 25, 12, 30)
        self.assertEqual(self.run_backup(now=now, day=now.date()), [])
        self.assertEqual(sorted(k[17:19] for k in self.s3.objects if k.startswith("cam01")), ["09", "10", "11"])

    def test_automatic_checks_follow_the_day(self):
        with tempfile.TemporaryDirectory() as d:
            check = lambda *t: self.run_backup(now=dt.datetime(2026, 12, *t), done=d + "/done")
            self.assertEqual(check(25, 8, 30), [])   # before 9: only the 3 days before
            self.assertEqual(len(self.s3.objects), 9 * 2 * 3)
            self.assertEqual(check(25, 9, 30), [])   # 9-10 is still being recorded
            self.assertEqual(len(self.s3.objects), 54)
            self.assertEqual(check(25, 10, 30), [])
            self.assertEqual(sorted(k for k in self.s3.objects if "12-25" in k),
                             ["cam01/2026-12-25/09.00.07-10.00.07.mp4", "cam12/2026-12-25/09.00.07-10.00.07.mp4"])
            self.srv.finds = self.srv.downloads = 0
            self.assertEqual(check(25, 11, 0), [])   # finished days are not asked for again, only today's 2 cameras
            self.assertEqual((self.srv.finds, self.srv.downloads), (2, 0))
            self.srv.skip = (15,)
            self.assertEqual(check(25, 17, 30), [])
            self.assertEqual(len(check(25, 18, 30)), 2)  # one missing hour per camera, reported when the day is over
            self.assertEqual(check(25, 19, 0), [])       # and only once
            self.srv.skip = ()
            self.assertEqual(check(26, 0, 30), [])       # the NVR found it after all
            self.assertEqual(len(self.s3.objects), 9 * 2 * 4)

    def test_each_camera_has_its_own_hours(self):
        self.cfg.update(HOURS="09:00-13:00,14:00-18:00", HOURS_1="08:00-09:30, 16:00-17:00")
        stored = lambda cam: sorted(k[17:19] for k in self.s3.objects if k.startswith(cam))
        self.srv.skip = (13,)  # outside the chosen hours, so not a problem
        with tempfile.TemporaryDirectory() as d:
            self.cfg["DAYS_BACK"] = "1"
            self.assertEqual(self.run_backup(done=d + "/done"), [])
            self.assertEqual(stored("cam01"), ["08", "09", "16"])
            self.assertEqual(stored("cam12"), ["09", "10", "11", "12", "14", "15", "16", "17"])
            self.assertEqual(self.s3.put, [("hours.json", {"1": [8, 9, 16], "12": [9, 10, 11, 12, 14, 15, 16, 17]})])
            self.assertEqual(self.run_backup(done=d + "/done"), [])  # sees that both cameras are finished
            self.srv.skip = (10,)
            self.cfg["HOURS_1"] = "08:00-12:00"      # changed hours: the finished day is looked at again
            problems = self.run_backup(done=d + "/done")
            self.assertEqual(stored("cam01"), ["08", "09", "11", "16"])
            self.assertEqual((len(problems), problems[0][:8], len(self.s3.put)), (1, "camera 1", 2))

    def test_nothing_before_the_start_date(self):
        self.cfg["START_DATE"] = "2026-12-24"
        self.assertEqual(self.run_backup(), [])
        self.assertEqual({k[6:16] for k in self.s3.objects}, {"2026-12-24"})

    def test_bad_hours_are_refused(self):
        for bad in ("9-13", "13:00-09:00", "09:00", "09:00-10:00-11:00", "09:00-13:00;14:00-18:00"):
            with self.assertRaises(SystemExit): backup.spans({"HOURS_2": bad}, 2)

    def test_automatic_checks_do_not_repeat_a_failed_conversion(self):
        with tempfile.TemporaryDirectory() as d:
            self.convert.side_effect = RuntimeError("conversion failed")
            self.assertEqual(len(self.run_backup(done=d + "/done")), 54)
            self.srv.downloads = 0
            self.assertEqual(self.run_backup(done=d + "/done"), [])
            self.assertEqual(self.srv.downloads, 0)

    def test_day_the_nvr_no_longer_has_is_not_retried(self):
        self.srv.gone = ("2026-12-22",)
        self.srv.finds = 0
        problems = self.run_backup(day=dt.date(2026, 12, 22))
        self.assertEqual((len(problems), self.srv.finds), (2, 2))
        self.assertIn("no recording", problems[0])

    def test_bad_dates_and_cameras_are_refused(self):
        today = NOW.date()
        self.assertEqual(backup.parse_day("yesterday", today), dt.date(2026, 12, 24))
        for bad in ("24-12-2026", "2026-12-26", ""):
            with self.assertRaises(SystemExit): backup.parse_day(bad, today)
        self.assertEqual(backup.parse_cameras("3, 2"), [2, 3])
        for bad in ("a", "0,2", "-1"):
            with self.assertRaises(SystemExit): backup.parse_cameras(bad)

    def test_only_a_backblaze_endpoint_is_accepted(self):
        for bad in ("", "s3.ap-south-1.amazonaws.com", "https://evil.com/s3.x.backblazeb2.com", "s3.x.backblazeb2.com.evil.com"):
            with self.assertRaises(SystemExit): backup.storage({"B2_ENDPOINT": bad, "B2_KEY_ID": "k", "B2_APPLICATION_KEY": "a", "B2_BUCKET": "b"})

    def test_queue_runs_in_order_and_takes_late_additions(self):
        with tempfile.TemporaryDirectory() as d:
            q, day = d + "/queue", dt.date(2026, 12, 25)
            self.assertEqual(list(backup.work([], q)), [])
            backup.add_job(q, day, [18])
            backup.add_job(q, day, [2, 3])
            open(q + "/0.json", "w").close()  # damaged: skipped, and must not block the others
            got = []
            for job in backup.work([(None, [9])], q):
                got.append(job)
                if len(got) == 2: backup.add_job(q, day, [4])
            self.assertEqual(got, [(None, [9]), (day, [18]), (day, [2, 3]), (day, [4])])
            self.assertEqual(backup.jobs(q), [])

    def run_main(self, d, *options, password='p"a=s#s'):
        with open(d + "/.env", "w") as f:
            f.write(f"CAMERAS=1,12\nNVR_URL=http://127.0.0.1:{self.srv.server_port}\nNVR_USER=admin\nNVR_PASS={password}\n"
                    f"B2_BUCKET=b\nRATE_MBPS=0\nWORK_DIR={self.cfg['WORK_DIR']}\n")
        argv = ["backup.py", "--config", d + "/.env", "--status", d + "/status.json", "--queue", d + "/queue", *options]
        with mock.patch("sys.argv", argv), mock.patch("backup.storage", return_value=self.s3), \
             mock.patch("backup.subprocess.run"), mock.patch("backup.report_status"):
            try:
                backup.main()
            except SystemExit as e:
                self.assertEqual(e.code, 1)
        with open(d + "/status.json") as f:
            return json.load(f)["state"]

    def test_whole_program_with_queue(self):
        with tempfile.TemporaryDirectory() as d:
            backup.add_job(d + "/queue", dt.date(2026, 12, 10), [1])
            backup.add_job(d + "/queue", dt.date(2026, 12, 11), [12])
            self.assertEqual(self.run_main(d), "complete")
            self.assertEqual({k[:16] for k in self.s3.objects}, {"cam01/2026-12-10", "cam12/2026-12-11"})
            backup.add_job(d + "/queue", dt.date(2026, 12, 12), [1])
            self.assertEqual(self.run_main(d, "--auto"), "complete")  # 3 days x 2 cameras, then the queue
            self.assertEqual(len(self.s3.objects), 9 * (2 + 3 * 2 + 1))

    def test_wrong_password_is_tried_once_for_the_whole_queue(self):
        with tempfile.TemporaryDirectory() as d:
            for n in (10, 11, 12): backup.add_job(d + "/queue", dt.date(2026, 12, n), [1])
            self.assertEqual(self.run_main(d, password="wrong"), "problems")
            self.assertEqual(self.srv.refused, 1)

    def test_wrong_password_pauses_automatic_checks_until_env_changes(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.run_main(d, "--auto", password="wrong"), "problems")
            real = os.path.getmtime
            unchanged = lambda p: real(p) - (1000 if p.endswith(".env") else 0)  # run_main writes .env anew
            with mock.patch("backup.os.path.getmtime", unchanged):
                self.run_main(d, "--auto", password="wrong")
                self.assertEqual(self.srv.refused, 1)
                with mock.patch("backup.REFUSED_WAIT", 0): self.run_main(d, "--auto", password="wrong")
                self.assertEqual(self.srv.refused, 2)
            self.assertEqual(self.run_main(d, "--auto"), "complete")
            self.assertFalse(os.path.exists(d + "/.env.refused"))

    def test_only_one_backup_at_a_time(self):
        with tempfile.NamedTemporaryFile() as f:
            first = backup.lock_or_exit(f.name)
            for quiet, code in ((False, "Another backup is still running"), (True, 0)):
                with self.assertRaises(SystemExit) as e: backup.lock_or_exit(f.name, quiet)
                self.assertEqual(e.exception.code, code)
            first.close()
            backup.lock_or_exit(f.name).close()

    def test_config_saved_by_notepad(self):
        with tempfile.TemporaryDirectory() as d:
            with open(d + "/.env", "wb") as f:
                f.write(b"\xef\xbb\xbfCAMERAS=2,3\r\nNVR_URL=http://x\r\nNVR_USER=u\r\nNVR_PASS=a=b #c\r\n")
            cfg = backup.load_config(d + "/.env")
        self.assertEqual((cfg["CAMERAS"], cfg["NVR_PASS"]), ([2, 3], "a=b #c"))

    def test_stop_ends_quickly_and_leaves_nothing_behind(self):
        self.addCleanup(backup.STOP.clear)
        real = self.s3.upload_fileobj
        def stop_during_third(stream, bucket, key, ExtraArgs):
            if len(self.s3.objects) == 2: backup.STOP.set()
            real(stream, bucket, key, ExtraArgs)
        self.s3.upload_fileobj = stop_during_third
        with self.assertRaises(backup.Stopped): self.run_backup()
        self.assertEqual(len(self.s3.objects), 2)

    def test_speed_cap(self):
        class Resp:
            def read(self, n): return b"x" * n
        s = backup.Stream(Resp(), 10**9, 8)  # 8 Mbps = 1 MB/s
        s.read(500_000)
        self.assertGreaterEqual(backup.time.monotonic() - s.t0, 0.49)


@unittest.skipUnless(gui, "needs tkinter")
class GuiTest(unittest.TestCase):
    def test_status_texts(self):
        up = {"name": "cam18/2026-12-26/09.00.08-10.00.08.mp4", "done": 50e6, "size": 100e6, "mbps": 22}
        s = {"state": "running", "alive": True, "updated": 0, "file": 3, "files": 10, "upload": up, "download": None}
        self.assertEqual(gui.describe(s), ("Uploading file 3 of 10", "Uploading Camera 18, 26 Dec, 09:00: 50 of 100 MB, 22 Mbps", 25.0))
        self.assertEqual(gui.describe({**s, "alive": False})[0], "Interrupted")
        for state in ("none", "starting", "checking", "stopping", "stopped", "complete"):
            self.assertTrue(gui.describe({"state": state, "alive": True, "updated": 0})[0])

    def test_status_file_goes_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(gui.read_status(d + "/s.json")["state"], "none")
            with mock.patch.dict(backup.STATUS, {"state": "running", "file": 1, "files": 1}):
                backup.write_status(d + "/s.json")
            self.assertTrue(gui.read_status(d + "/s.json")["alive"])
            self.assertFalse(gui.read_status(d + "/s.json", now=backup.time.time() + 20)["alive"])

    def test_s3_table_counts_each_hour_once(self):
        a, b = "cam02/2026-12-25/09.00.00-10.00.00", "cam02/2026-12-25/10.00.00-11.00.00"
        counts = gui.count_files([a + ".cpv", a + ".mp4", b + ".cpv", "other/file"])
        self.assertEqual(counts, {(2, "2026-12-25"): (1, 1)})
        self.assertEqual(gui.count_files([a + ".mp4", b + ".mp4"], {2: [10]}), {(2, "2026-12-25"): (1, 0)})
        split = ["cam01/2026-12-12/08.00.00-08.20.54.mp4", "cam01/2026-12-12/08.20.54-09.00.00.mp4"]
        self.assertEqual(gui.count_files(split), {(1, "2026-12-12"): (1, 0)})
        self.assertEqual([gui.cell(c, 9) for c in ((9, 0), (1, 1), (0, 0))], ["OK", "1 of 9 (1 old)", "-"])


class ConvertTest(unittest.TestCase):
    def test_relabels_frames_and_leaves_video_bytes_alone(self):
        def frame(tag, end, data):
            n = 24 + len(data) + 8
            return tag + b"\xfd\0\0\0" + b"\1\0\0\0" + struct.pack("<I", n) + b"\0" * 8 + data + end + struct.pack("<I", n)
        index = b"DHII" + struct.pack("<I", 64) + frame(b"CPAV", b"cpav", b"stale")[:56].ljust(56, b"\0")
        tricky = b"video CPAV cpav bytes"
        data = index + frame(b"CPAV", b"cpav", tricky) + b"garbage" + frame(b"CPAV", b"cpav", b"two") + b"CPAV cut"
        self.assertEqual(list(dav_frames(data)), [frame(b"DHAV", b"dhav", tricky), frame(b"DHAV", b"dhav", b"two")])


if __name__ == "__main__":
    unittest.main()
