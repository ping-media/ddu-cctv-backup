"""Run: python3 viewer/test_api.py   (needs boto3; uses a fake bucket listing, never contacts Backblaze)"""
import datetime as dt, http.client, io, json, os, pathlib, sys, threading, time, unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent / "api"))
import index

PASSWORD = "correct horse ü battery"
ENV = {"VIEWER_PASSWORD": PASSWORD, "B2_ENDPOINT": "s3.eu-central-003.backblazeb2.com",
       "B2_KEY_ID": "003example", "B2_APPLICATION_KEY": "secret-key", "B2_BUCKET": "bucket"}
KEYS = ["cam02/2026-12-25/09.00.00-10.00.00.mp4", "cam02/2026-12-25/09.00.00-10.00.00.cpv", "cam02/2026-12-25/10.00.00-11.00.00.cpv", "cam11/2026-12-25/09.00.07-10.00.07.mp4"]


class ApiTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict(os.environ, ENV), mock.patch("index.time.sleep"),
                  mock.patch.object(index.handler, "log_message", lambda *a: None)):
            p.start()
            self.addCleanup(p.stop)
        self.client = index.s3()  # real client: links are signed locally, without contacting Backblaze

        def listing(Bucket, Prefix, Delimiter=None, StartAfter="", MaxKeys=1000):
            if Delimiter:
                return {"CommonPrefixes": [{"Prefix": p} for p in sorted({k[:6] for k in KEYS})]}
            found = [k for k in sorted(KEYS) if k.startswith(Prefix) and k > StartAfter]
            if Prefix.count("/") == 1:  # whole camera: two at a time, to test long lists
                return {"Contents": [{"Key": k, "Size": 5} for k in found[:2]], "IsTruncated": len(found) > 2}
            return {"Contents": [{"Key": k, "Size": 5} for k in found]}

        def timed(**kw):  # later in KEYS means uploaded later
            r = listing(**kw)
            for o in r.get("Contents", []):
                o["LastModified"] = dt.datetime(2026, 12, 31, 5, KEYS.index(o["Key"]), tzinfo=dt.timezone.utc)
            return r
        self.client.list_objects_v2 = timed
        self.hours = None

        def get_object(Bucket, Key):
            if self.hours is None: raise index.ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            return {"Body": io.BytesIO(json.dumps(self.hours).encode())}
        self.client.get_object = get_object
        p = mock.patch("index.s3", return_value=self.client)
        p.start()
        self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), index.handler)
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def call(self, method="GET", query="", body=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        c.request(method, "/api" + query, body, {"Cookie": cookie} if cookie else {})
        r = c.getresponse()
        text = r.read()
        c.close()
        return r.status, json.loads(text) if r.headers["Content-Type"] == "application/json" else text, r.headers

    def login(self):
        status, _, headers = self.call("POST", body=json.dumps({"password": PASSWORD}))
        self.assertEqual(status, 200)
        for flag in ("Secure", "HttpOnly", "SameSite=Strict"): self.assertIn(flag, headers["Set-Cookie"])
        return headers["Set-Cookie"].split(";")[0]

    def test_nothing_without_signing_in(self):
        good = self.login()
        expires = good.split("=")[1].split(".")[0]
        old = str(int(time.time()) - 1)
        for cookie in (None, "__Host-session=", good[:-1] + ("0" if good[-1] != "0" else "1"),
                       good.replace(expires, str(int(expires) + 1)), f"__Host-session={old}.{index.sign(old)}"):
            for query in ("", "?camera=2&date=2026-12-25"):
                status, data, _ = self.call(query=query, cookie=cookie)
                self.assertEqual((status, list(data)), (401, ["error"]), cookie)

    def test_wrong_passwords(self):
        for body in ('{"password": "x"}', '{"password": ""}', "{}", '{"password": null}', '{"password": ["a"]}', r'{"password": "\ud800"}'):
            status, _, headers = self.call("POST", body=body)
            self.assertEqual((status, headers["Set-Cookie"]), (401, None), body)
        for body in ("", "[]", "not json", b"\xff", "x" * 3000):
            self.assertEqual(self.call("POST", body=body)[0], 400)

    def test_changed_password_signs_out(self):
        cookie = self.login()
        with mock.patch.dict(os.environ, {"VIEWER_PASSWORD": "another long password"}):
            self.assertEqual(self.call(cookie=cookie)[0], 401)

    def test_cameras_and_files(self):
        cookie = self.login()
        self.assertEqual(self.call(cookie=cookie)[1], {"cameras": [2, 11], "first": "2026-12-25", "hours": {}})
        self.hours = {"1": [8, 9, 18], "2": [9]}  # camera 1 has nothing stored yet
        self.assertEqual(self.call(cookie=cookie)[1], {"cameras": [1, 2, 11], "first": "2026-12-25", "hours": self.hours})
        status, data, headers = self.call(query="?camera=2&date=2026-12-25", cookie=cookie)
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        f, original = data["files"]  # one entry per hour, the .mp4 if there is one
        self.assertEqual((original["start"], original["play"]), ("10:00:00", None))
        self.assertIn(".cpv", original["download"])
        self.assertEqual((f["start"], f["end"], f["size"]), ("09:00:00", "10:00:00", 5))
        for link in (f["play"], f["download"]):
            self.assertTrue(link.startswith("https://bucket.s3.eu-central-003.backblazeb2.com/cam02/2026-12-25/"), link)
            self.assertIn("X-Amz-Expires=21600", link)
            self.assertNotIn(ENV["B2_APPLICATION_KEY"], link)

    def test_summary_for_the_calendar(self):
        cookie = self.login()
        KEYS.append("cam02/2026-12-27/16.59.58-17.59.58.mp4")
        self.addCleanup(KEYS.pop)
        def days(first, last): return self.call(query=f"?from={first}&to={last}", cookie=cookie)[1]["days"]
        self.assertEqual(days("2026-12-01", "2026-12-26"), {"2026-12-25": {
            "2": {"mp4": [9], "cpv": [10], "size": 15}, "11": {"mp4": [9], "cpv": [], "size": 5}}})
        self.assertEqual(days("2026-12-26", "2026-12-27"), {"2026-12-27": {"2": {"mp4": [17], "cpv": [], "size": 5}}})
        for query in ("?from=2026-12-01", "?from=2026-12-02&to=2026-12-01", "?from=2020-01-01&to=2026-12-01", "?from=2026-02-30&to=2026-03-01"):
            self.assertEqual(self.call(query=query, cookie=cookie)[0], 400, query)
        self.assertEqual(self.call(query="?from=2026-12-01&to=2026-12-02")[0], 401)

    def test_last_upload(self):
        cookie = self.login()
        KEYS.append("cam02/2026-12-20/08.00.00-09.00.00.mp4")  # an old day, uploaded last
        self.addCleanup(KEYS.pop)
        self.assertEqual(self.call(query="?latest=1", cookie=cookie)[1], {"latest": {
            "at": "2026-12-31T05:04:00+00:00", "camera": 2, "date": "2026-12-20", "start": "08:00"}})
        self.assertEqual(self.call(query="?latest=1")[0], 401)
        with mock.patch.object(index, "cameras", return_value=[]):
            self.assertEqual(self.call(query="?latest=1", cookie=cookie)[1], {"latest": None})

    def test_bad_camera_or_date(self):
        cookie = self.login()
        for query in ("?camera=2", "?camera=a&date=2026-12-25", "?camera=2&date=../../x", "?camera=2&date=2026-12-25/", "?camera=1000&date=2026-12-25"):
            self.assertEqual(self.call(query=query, cookie=cookie)[0], 400, query)

    def test_no_way_to_delete_or_change(self):
        cookie = self.login()
        for method in ("DELETE", "PUT", "PATCH"):
            self.assertEqual(self.call(method, "?camera=2&date=2026-12-25", cookie=cookie)[0], 501)

    def test_missing_or_weak_settings_are_refused(self):
        with mock.patch.dict(os.environ, {"VIEWER_PASSWORD": "short"}):
            self.assertEqual(self.call("POST", body='{"password": "short"}')[0], 500)
        with mock.patch.dict(os.environ, {"B2_BUCKET": ""}):
            self.assertIn("B2_BUCKET", self.call()[1]["error"])

        for bad in ("s3.ap-south-1.amazonaws.com", "s3.x.backblazeb2.com.evil.com"):
            with mock.patch.dict(os.environ, {"B2_ENDPOINT": bad}):
                self.assertEqual(self.call()[0], 500)

    def test_storage_error_hides_details(self):
        cookie = self.login()
        self.client.list_objects_v2 = mock.Mock(side_effect=index.ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2"))
        with mock.patch("builtins.print"):
            status, data, _ = self.call(cookie=cookie)
        self.assertEqual(status, 502)
        self.assertNotIn("AccessDenied", data["error"])


if __name__ == "__main__":
    unittest.main()
