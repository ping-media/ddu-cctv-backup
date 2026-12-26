#!/usr/bin/env python3
"""Turn a CP PLUS .cpv recording into a normal .mp4:  convert.py in.cpv [out.mp4]   (needs ffmpeg)

.cpv is the Dahua .dav format with its frame labels renamed, so rename them back and let ffmpeg
repackage. Video is copied, not re-encoded.
"""
import mmap, os, struct, subprocess, sys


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


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) == 3 else os.path.splitext(src)[0] + ".mp4"
    if os.path.exists(out):
        sys.exit(f"{out} already exists")
    ff = subprocess.Popen([os.environ.get("FFMPEG", "ffmpeg"), "-loglevel", "error", "-n",
                           # keep the NVR's own times; without this an hour drifts by about 30 s
                           "-copyts", "-start_at_zero", "-f", "dhav", "-i", "pipe:0", "-c:v", "copy", "-tag:v", "hvc1", "-c:a", "aac", out],
                          stdin=subprocess.PIPE)
    count = 0
    with open(src, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as d:
        try:
            for frame in dav_frames(d):
                ff.stdin.write(frame)
                count += 1
            ff.stdin.close()
        except BrokenPipeError:
            pass  # ffmpeg quit early; its exit code is reported below
    if ff.wait() or not count:
        sys.exit(f"FAILED: ffmpeg exit {ff.returncode}, {count} frames read")
    print(f"{out}: {count} frames")


if __name__ == "__main__":
    main()
