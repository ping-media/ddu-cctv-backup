"""The viewer's only server code: checks the password, lists recordings, hands out temporary video links.

GET  /api                          -> {"cameras": [2, 3]}
GET  /api?camera=2&date=2026-12-25 -> {"files": [{"start", "end", "size", "play", "download"}]}
                                      "play" is null for a .cpv, which browsers cannot show
POST /api {"password": "..."}      -> signs in;  {"logout": true} -> signs out
"""
import hashlib, hmac, json, os, re, time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

SETTINGS = ("VIEWER_PASSWORD", "B2_ENDPOINT", "B2_KEY_ID", "B2_APPLICATION_KEY", "B2_BUCKET")
ENDPOINT = re.compile(r"(?:https://)?(s3\.([a-z0-9-]+)\.backblazeb2\.com)/?")
SESSION = 7 * 24 * 3600  # seconds signed in
LINK = 6 * 3600          # seconds a video link works
NAME = re.compile(r"(\d\d\.\d\d\.\d\d)-(\d\d\.\d\d\.\d\d)\.(mp4|cpv)")


def s3():
    """Client for Backblaze B2, which speaks the same protocol as Amazon S3."""
    host, region = ENDPOINT.fullmatch(os.environ["B2_ENDPOINT"].strip()).groups()
    return boto3.client("s3", region_name=region, endpoint_url=f"https://{host}",
                        aws_access_key_id=os.environ["B2_KEY_ID"], aws_secret_access_key=os.environ["B2_APPLICATION_KEY"],
                        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))


def sign(expires):
    # Changing the password or the Backblaze key signs out every device
    key = hashlib.sha256(f"{os.environ['B2_APPLICATION_KEY']}\n{os.environ['VIEWER_PASSWORD']}".encode()).digest()
    return hmac.new(key, f"viewer-session:{expires}".encode(), hashlib.sha256).hexdigest()


def signed_in(cookies):
    m = re.search(r"(?:^|;\s*)__Host-session=(\d{1,12})\.([0-9a-f]{64})(?:;|$)", cookies or "", re.A)
    return bool(m) and hmac.compare_digest(m[2], sign(m[1])) and int(m[1]) > time.time()


def cameras(client):
    r = client.list_objects_v2(Bucket=os.environ["B2_BUCKET"], Prefix="cam", Delimiter="/")
    return [int(m[1]) for p in r.get("CommonPrefixes", []) if (m := re.fullmatch(r"cam(\d+)/", p["Prefix"]))]


def files(client, camera, date):
    bucket, prefix = os.environ["B2_BUCKET"], f"cam{camera:02d}/{date}/"

    found = {}
    # .cpv sorts before .mp4, so a converted recording replaces its original in the list
    for o in client.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", []):
        if m := NAME.fullmatch(o["Key"][len(prefix):]):
            # One link does both: backup.py stored the file as an attachment, which a video player ignores
            link = client.generate_presigned_url("get_object", ExpiresIn=LINK, Params={"Bucket": bucket, "Key": o["Key"]})
            found[m[1], m[2]] = {"start": m[1].replace(".", ":"), "end": m[2].replace(".", ":"), "size": o["Size"],
                                 "play": link if m[3] == "mp4" else None, "download": link}
    return [found[k] for k in sorted(found)]


class handler(BaseHTTPRequestHandler):
    def reply(self, code, data, cookie=None):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            value, age = cookie
            self.send_header("Set-Cookie", f"__Host-session={value}; Max-Age={age}; Path=/; Secure; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def ready(self):
        missing = [k for k in SETTINGS if not os.environ.get(k)]
        if missing:
            self.reply(500, {"error": "Missing in Vercel settings: " + ", ".join(missing)})
        elif len(os.environ["VIEWER_PASSWORD"]) < 16:
            self.reply(500, {"error": "VIEWER_PASSWORD must be at least 16 characters"})
        elif not ENDPOINT.fullmatch(os.environ["B2_ENDPOINT"].strip()):
            self.reply(500, {"error": "B2_ENDPOINT must look like s3.eu-central-003.backblazeb2.com"})
        else:
            return True

    def do_POST(self):
        if not self.ready():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length)) if 0 < length <= 2000 else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return self.reply(400, {"error": "Bad request"})
        if data.get("logout"):
            return self.reply(200, {}, cookie=("", 0))
        if not hmac.compare_digest(str(data.get("password", "")).encode("utf-8", "replace"),
                                   os.environ["VIEWER_PASSWORD"].encode("utf-8", "replace")):
            time.sleep(1)
            return self.reply(401, {"error": "Wrong password"})
        expires = int(time.time()) + SESSION
        self.reply(200, {}, cookie=(f"{expires}.{sign(expires)}", SESSION))

    def do_GET(self):
        if not self.ready():
            return
        if not signed_in(self.headers.get("Cookie")):
            return self.reply(401, {"error": "Please sign in"})
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        try:
            if not q:
                return self.reply(200, {"cameras": cameras(s3())})
            camera, date = q.get("camera", ""), q.get("date", "")
            if not (re.fullmatch(r"[0-9]{1,3}", camera) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date)):
                return self.reply(400, {"error": "Bad camera or date"})
            self.reply(200, {"files": files(s3(), int(camera), date)})
        except (BotoCoreError, ClientError) as e:
            print("Backblaze error:", type(e).__name__, e)  # details go to the Vercel log only
            self.reply(502, {"error": "Could not read the Backblaze bucket. Check the B2 settings."})
