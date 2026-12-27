#!/usr/bin/env python3
"""Turn a CP PLUS .cpv recording into a normal .mp4:  convert.py in.cpv [out.mp4]   (needs ffmpeg)

.cpv is the Dahua .dav format with its frame labels renamed, so rename them back and let ffmpeg
repackage. Video is copied, not re-encoded.
"""
import mmap, os, re, struct, subprocess, sys


def dav_frames(d):
    """Yield each frame of .cpv data relabelled as standard .dav."""
    i = 0
    while 0 <= i <= len(d) - 24:
        tag, n = d[i:i + 4], 0
        if tag == b"DHII":  # index block: skip it, it holds leftovers of older recordings
            n = struct.unpack_from("<I", d, i + 4)[0]
        elif tag == b"CPAV":
            n = struct.unpack_from("<I", d, i + 12)[0]
            if n >= 32 and d[i + n - 8:i + n - 4] == b"cpav":
                yield b"DHAV" + d[i + 4:i + n - 8] + b"dhav" + d[i + n - 4:i + n]
            else:
                n = 0
        i = i + n if n else d.find(b"CPAV", i + 1)  # damaged spot: jump to the next frame


def ffmpeg():
    if os.environ.get("FFMPEG"):
        return os.environ["FFMPEG"]
    try:
        import imageio_ffmpeg  # pip package that brings its own ffmpeg; used on the Windows laptop
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return "ffmpeg"


def convert(src, out):
    """Write src as .mp4 to out (overwrites). Returns its length in seconds; raises RuntimeError if it fails."""
    ff = subprocess.Popen([ffmpeg(), "-loglevel", "error", "-y",
                           # keep the NVR's own times; without this an hour drifts by about 30 s
                           "-copyts", "-start_at_zero", "-f", "dhav", "-i", "pipe:0", "-c:v", "copy", "-tag:v", "hvc1",
                           # faststart: index at the front, so browsers can start and skip quickly
                           "-c:a", "aac", "-movflags", "+faststart", out], stdin=subprocess.PIPE)
    count = 0
    try:
        with open(src, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as d:
            for frame in dav_frames(d):
                try:
                    ff.stdin.write(frame)
                except OSError:  # ffmpeg quit early; its exit code is reported below
                    break
                count += 1
    except BaseException:
        ff.kill()
        raise
    finally:
        try:
            ff.stdin.close()
        except OSError:
            pass
    if ff.wait() or not count:
        raise RuntimeError(f"conversion failed: ffmpeg exit {ff.returncode}, {count} frames read")
    info = subprocess.run([ffmpeg(), "-hide_banner", "-i", out], stdin=subprocess.DEVNULL, capture_output=True).stderr
    m = re.search(rb"Duration: (\d+):(\d+):([\d.]+)", info)
    if not m or b"Video:" not in info:
        raise RuntimeError("conversion failed: the .mp4 has no video")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) == 3 else os.path.splitext(src)[0] + ".mp4"
    if os.path.exists(out):
        sys.exit(f"{out} already exists")
    try:
        print(f"{out}: {convert(src, out):.0f} seconds")
    except (OSError, RuntimeError) as e:
        sys.exit(f"FAILED: {e}")


if __name__ == "__main__":
    main()
