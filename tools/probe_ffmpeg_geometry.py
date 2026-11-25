"""What does ffmpeg actually print at startup, and does the geometry regex match?

The provider learns the decoded frame size by regexing ffmpeg's stderr:

    re.search(r"rawvideo.*?,\\s*(\\d+)x(\\d+)", text)   then
    re.search(r"Video:.*?,\\s*(\\d+)x(\\d+)", text)

On a failing run the captured log was **empty** and ffmpeg had produced no bytes, so
either ffmpeg genuinely printed nothing or the drain thread lost the text. This probe
captures ffmpeg's stderr synchronously (no thread) for a real scrcpy FIFO and prints
every line plus which of the two patterns matched, and when.

Distinguishes three startup outcomes, which the provider currently collapses into one
"no geometry" error:

  A. ffmpeg prints the input stream line (matroska/webm, no WxH) then the output line
     (rawvideo, 1600x720)  -> normal;
  B. ffmpeg prints nothing at all before being killed -> producer starvation;
  C. ffmpeg prints something that both patterns fail to match -> regex gap.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time

SERIAL_DEFAULT = "adb-10608373C6104128-BhnWQJ._adb-tls-connect._tcp"
W, H = 1612, 720
PAT_A = re.compile(r"rawvideo.*?,\s*(\d+)x(\d+)")
PAT_B = re.compile(r"Video:.*?,\s*(\d+)x(\d+)")


def run_once(serial: str, settle: float = 6.0) -> dict:
    td = tempfile.mkdtemp(prefix="geo-")
    fifo = os.path.join(td, "s.mkv")
    os.mkfifo(fifo, 0o600)
    scrcpy = subprocess.Popen(
        ["scrcpy", "-s", serial, "-Verror", "--no-window", "--no-playback",
         "--no-audio", "--no-control", "--video-codec=h264", "--video-bit-rate=8M",
         "--max-fps=15", f"--max-size={max(W, H)}", f"--record={fifo}",
         "--record-format=mkv"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ff = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
         "-probesize", "500000", "-analyzeduration", "0", "-flags", "+low_delay",
         "-f", "matroska", "-i", fifo,
         "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    text = ""
    matched_at = None
    assert ff.stderr is not None
    os.set_blocking(ff.stderr.fileno(), False)
    deadline = time.monotonic() + settle
    while time.monotonic() < deadline:
        chunk = ff.stderr.read(8192)
        if chunk:
            text += chunk.decode("utf-8", "replace")
            if matched_at is None and (PAT_A.search(text) or PAT_B.search(text)):
                matched_at = round(settle - (deadline - time.monotonic()), 2)
        elif ff.poll() is not None:
            break
        else:
            time.sleep(0.02)
    rc = ff.poll()
    for p in (ff, scrcpy):
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
    try:
        os.unlink(fifo)
        os.rmdir(td)
    except OSError:
        pass
    return {"text": text, "rc": rc, "matched_at": matched_at,
            "pat_a": bool(PAT_A.search(text)), "pat_b": bool(PAT_B.search(text))}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", default=SERIAL_DEFAULT)
    ap.add_argument("--cycles", type=int, default=4)
    args = ap.parse_args()

    for i in range(args.cycles):
        r = run_once(args.serial)
        verdict = ("A: output line matched" if r["pat_a"] else
                   "B: nothing printed" if not r["text"].strip() else
                   "C: printed but unmatched")
        print(f"--- cycle {i}: {verdict} (ffmpeg rc={r['rc']}, "
              f"matched_at={r['matched_at']}s, pat_b={r['pat_b']})")
        if r["text"].strip():
            for line in r["text"].strip().splitlines()[-8:]:
                print(f"      {line}")
        else:
            print("      (ffmpeg stderr empty)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
