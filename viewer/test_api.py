"""Run: python3 viewer/test_api.py   (needs boto3; uses a fake bucket listing, never contacts Backblaze)"""
import http.client, json, os, pathlib, sys, threading, time, unittest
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
        self.client.list_objects_v2 = lambda Bucket, Prefix, Delimiter=None: (
            {"CommonPrefixes": [{"Prefix": p} for p in sorted({k[:6] for k in KEYS})]} if Delimiter else
            {"Contents": [{"Key": k, "Size": 5} for k in sorted(KEYS) if k.startswith(Prefix)]})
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
        self.assertEqual(self.call(cookie=cookie)[1], {"cameras": [2, 11]})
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
