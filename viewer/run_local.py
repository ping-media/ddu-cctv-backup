"""Try the viewer on this computer: http://localhost:8799 (settings come from viewer/.env)

python3 viewer/run_local.py                    recordings from the real Backblaze bucket
python3 viewer/run_local.py local-recordings   recordings from a folder laid out like the bucket, no Backblaze account needed
Needs boto3. Only this computer can open it.
"""
import io, json, os, pathlib, re, sys
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from urllib.parse import unquote

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "api"))
import index

TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".mp4": "video/mp4", ".woff2": "font/woff2"}
FOLDER = pathlib.Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None


class FolderBucket:
    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO((FOLDER / Key).read_bytes() if (FOLDER / Key).exists() else b"{}")}

    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, StartAfter="", MaxKeys=1000):
        if Delimiter:
            return {"CommonPrefixes": [{"Prefix": p.name + "/"} for p in sorted(FOLDER.glob("cam*"))]}
        files = {p.relative_to(FOLDER).as_posix(): p.stat().st_size for p in FOLDER.glob("cam*/*/*.mp4")}
        return {"Contents": [{"Key": k, "Size": files[k], "LastModified": datetime.fromtimestamp((FOLDER / k).stat().st_mtime, timezone.utc)}
                             for k in sorted(files) if k.startswith(Prefix) and k > StartAfter]}

    def generate_presigned_url(self, _, ExpiresIn, Params):
        return "/video/" + Params["Key"]


class Local(index.handler):
    protocol_version = "HTTP/1.1"
    headers_to_add = [(h["key"], h["value"].replace("media-src", "media-src 'self'"))
                      for h in json.loads((HERE / "vercel.json").read_text())["headers"][0]["headers"]]

    def log_message(self, *a): pass

    def end_headers(self):
        for h in self.headers_to_add:
            self.send_header(*h)
        super().end_headers()

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/api":
            return super().do_GET()
        video = FOLDER and path.startswith("/video/")
        root = FOLDER if video else HERE / "public"
        file = (root / unquote(path.removeprefix("/video") if video else path).lstrip("/")).resolve()
        if path == "/":
            file = root / "index.html"
        if not file.is_relative_to(root) or not file.is_file() or file.suffix not in TYPES:
            return self.send_error(404)
        size = file.stat().st_size
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        first, last = (int(m[1]), min(int(m[2] or size - 1), size - 1)) if m else (0, size - 1)
        if first > last:
            return self.send_error(416)
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", TYPES[file.suffix])
        self.send_header("Content-Length", str(last - first + 1))
        self.send_header("Accept-Ranges", "bytes")
        if m:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        if video:
            self.send_header("Content-Disposition", f'attachment; filename="{"_".join(file.parts[-3:])}"')
        self.end_headers()
        left = last - first + 1
        try:
            with open(file, "rb") as f:
                f.seek(first)
                while left > 0 and (data := f.read(min(left, 1 << 20))):
                    self.wfile.write(data)
                    left -= len(data)
        except OSError:
            self.close_connection = True  # the browser skipped elsewhere


if __name__ == "__main__":
    for line in (HERE / ".env").read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.startswith("#"):
            os.environ[key.strip()] = value
    if FOLDER:
        os.environ.update(B2_ENDPOINT="s3.x.backblazeb2.com", B2_KEY_ID="-", B2_APPLICATION_KEY="-", B2_BUCKET="-")
        index.s3 = FolderBucket
    print("Open http://localhost:8799 in Chrome (Ctrl+C to stop)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 8799), Local).serve_forever()
