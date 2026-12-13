"""Does ffmpeg duplicate frames into the capture pipeline, and can it be stopped?

The geometry probe showed ffmpeg reporting `dup=3290` against `frame=3304` in a 4 s
window on a screen that is nearly static. Those duplicates are real decodes: each one
is a full 1600x720 BGR frame written to stdout, where the provider reshapes it into a
numpy array and publishes it. A duplicated frame is a frame the vision stage will
happily process again for no new information.

ffmpeg n9 renamed `-vsync` to `-fps_mode`, and the provider sets neither, so the
default `fps_mode` applies (cfr-style duplication to hold the timeline).

This measures, on the same FIFO/scrcpy setup the provider uses:

  * bytes written to stdout per second, default vs `-fps_mode passthrough`;
  * decoded frame rate;
  * duplicate count as ffmpeg itself reports it;
  * whether the first frame arrives sooner (startup latency, which is the intermittent
    failure mode).

It does NOT change the provider: this is measurement only, so the report can state the
cost and the candidate fix with numbers instead of intuition.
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
DUP = re.compile(r"dup=(\d+)")


def run(serial: str, extra: list[str], seconds: float = 6.0) -> dict:
    td = tempfile.mkdtemp(prefix="fps-")
    fifo = os.path.join(td, "s.mkv")
    os.mkfifo(fifo, 0o600)
    scrcpy = subprocess.Popen(
        ["scrcpy", "-s", serial, "-Verror", "--no-window", "--no-playback",
         "--no-audio", "--no-control", "--video-codec=h264", "--video-bit-rate=8M",
         "--max-fps=15", f"--max-size={max(W, H)}", f"--record={fifo}",
         "--record-format=mkv"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # `-fps_mode` is an OUTPUT option: it must appear after `-i`, or ffmpeg treats it
    # as an input option and exits with nothing on stdout (measured: 0 frames when
    # placed before the input, which is why the first probe run looked like a total
    # regression rather than a comparison).
    ff = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
         "-probesize", "500000", "-analyzeduration", "0", "-flags", "+low_delay",
         "-f", "matroska", "-i", fifo,
         *extra,
         "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    assert ff.stdout is not None and ff.stderr is not None
    os.set_blocking(ff.stdout.fileno(), False)
    os.set_blocking(ff.stderr.fileno(), False)

    total = 0
    stderr_text = ""
    first_frame_at = None
    deadline = time.monotonic() + seconds
    started = time.monotonic()
    while time.monotonic() < deadline:
        chunk = ff.stdout.read(1 << 22)
        if chunk:
            total += len(chunk)
            if first_frame_at is None and total >= 1600 * 720 * 3:
                first_frame_at = time.monotonic() - started
        err = ff.stderr.read(65536)
        if err:
            stderr_text += err.decode("utf-8", "replace")
        if not chunk and not err:
            if ff.poll() is not None:
                break
            time.sleep(0.01)
    elapsed = time.monotonic() - started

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

    frame_bytes = 1600 * 720 * 3
    dups = [int(m) for m in DUP.findall(stderr_text)]
    return {
        "bytes": total,
        "frames": total / frame_bytes,
        "fps": (total / frame_bytes) / elapsed if elapsed else 0.0,
        "elapsed": elapsed,
        "first_frame_at": first_frame_at,
        "dup": max(dups) if dups else None,
        "stderr_tail": stderr_text.strip().splitlines()[-2:] if stderr_text.strip() else [],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", default=SERIAL_DEFAULT)
    ap.add_argument("--seconds", type=float, default=6.0)
    args = ap.parse_args()

    variants = [
        ("default (no fps_mode)", []),
        ("-fps_mode passthrough", ["-fps_mode", "passthrough"]),
        ("default (repeat)", []),
        ("-fps_mode passthrough", ["-fps_mode", "passthrough"]),
    ]
    results: dict[str, list[dict]] = {}
    for label, extra in variants:
        r = run(args.serial, extra, args.seconds)
        results.setdefault(label, []).append(r)
        print(f"{label:24s} frames={r['frames']:7.1f} fps={r['fps']:5.1f} "
              f"MiB={r['bytes']/1048576:7.1f} dup={r['dup']} "
              f"first_frame={('%.2fs' % r['first_frame_at']) if r['first_frame_at'] else 'none'}")

    print()
    for label, rs in results.items():
        avg_fps = sum(r["fps"] for r in rs) / len(rs)
        avg_mib = sum(r["bytes"] for r in rs) / len(rs) / 1048576
        print(f"  {label:24s} mean fps={avg_fps:5.1f}  mean MiB={avg_mib:7.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
