"""Root-cause the intermittent scrcpy startup failure, with direct process control.

The provider-level observation said "ffmpeg did not report a frame geometry" and the
captured stderr was empty. Both readings are suspect:

  * `_scrcpy_returncode()` returned None on the failing run, so scrcpy was still
    ALIVE when ffmpeg exited -- the decoder died, not the producer;
  * `_ffmpeg_stderr_log` is filled by a background drain thread, so reading it
    immediately after a fast failure can legitimately show nothing yet. Empty there
    is not evidence that ffmpeg printed nothing.

So this probe reproduces the failure at the shell level: same FIFO, same scrcpy argv,
same ffmpeg argv as the provider builds, run back-to-back in a tight loop so the
previous instance's teardown overlaps the next start. When ffmpeg exits early, its
stderr is captured synchronously from the pipe, so the explanation is what the
process actually said.

Usage: .venv/bin/python tools/probe_scrcpy_startup.py --cycles 8
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SERIAL_DEFAULT = "adb-10608373C6104128-BhnWQJ._adb-tls-connect._tcp"
WIDTH, HEIGHT = 1612, 720


def scrcpy_argv(serial: str, fifo: str) -> list[str]:
    return ["scrcpy", "-s", serial, "-Verror",
            "--no-window", "--no-playback", "--no-audio", "--no-control",
            "--video-codec=h264", "--video-bit-rate=8M", "--max-fps=15",
            f"--max-size={max(WIDTH, HEIGHT)}",
            f"--record={fifo}", "--record-format=mkv"]


def ffmpeg_argv(fifo: str) -> list[str]:
    return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
            "-probesize", "500000", "-analyzeduration", "0",
            "-flags", "+low_delay",
            "-f", "matroska", "-i", fifo,
            "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"]


def one_attempt(serial: str, timeout: float = 12.0) -> tuple[bool, str]:
    """Mirror the provider: start scrcpy on a FIFO, decode with ffmpeg, read bytes."""
    td = tempfile.mkdtemp(prefix="probe-fifo-")
    fifo = os.path.join(td, "stream.mkv")
    os.mkfifo(fifo, 0o600)
    scrcpy = subprocess.Popen(scrcpy_argv(serial, fifo), stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE)
    ff = subprocess.Popen(ffmpeg_argv(fifo), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    note = []
    try:
        # Read the first raw frame (or fail early), bounded by `timeout`.
        deadline = time.monotonic() + timeout
        got = bytearray()
        frame_bytes = 1600 * 720 * 3
        assert ff.stdout is not None
        os.set_blocking(ff.stdout.fileno(), False)
        while time.monotonic() < deadline and len(got) < frame_bytes:
            chunk = ff.stdout.read(1 << 20)
            if chunk:
                got.extend(chunk)
            elif ff.poll() is not None:
                note.append(f"ffmpeg exited rc={ff.returncode}")
                break
            else:
                time.sleep(0.02)
        ok = len(got) >= frame_bytes
        if not ok and ff.poll() is None:
            note.append(f"timeout after {len(got)} bytes")
        return ok, "; ".join(note)
    finally:
        for proc in (ff, scrcpy):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        # Capture what each process actually said, synchronously.
        try:
            if ff.stderr is not None:
                err = ff.stderr.read().decode("utf-8", "replace")
                if err.strip():
                    tail = " | ".join(err.strip().splitlines()[-4:])
                    note.append(f"ffmpeg stderr: {tail}")
        except Exception:
            pass
        try:
            if scrcpy.stderr is not None:
                err = scrcpy.stderr.read().decode("utf-8", "replace")
                if err.strip():
                    tail = " | ".join(err.strip().splitlines()[-4:])
                    note.append(f"scrcpy stderr: {tail}")
        except Exception:
            pass
        try:
            os.unlink(fifo)
            os.rmdir(td)
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", default=SERIAL_DEFAULT)
    ap.add_argument("--cycles", type=int, default=8)
    ap.add_argument("--gap", type=float, default=0.0,
                    help="seconds between attempts (0 reproduces teardown overlap)")
    args = ap.parse_args()

    ok = fail = 0
    for i in range(args.cycles):
        good, note = one_attempt(args.serial)
        if good:
            ok += 1
            print(f"  {i}: OK")
        else:
            fail += 1
            print(f"  {i}: FAIL — {note}")
        if args.gap:
            time.sleep(args.gap)

    print(f"\nok={ok} fail={fail} of {args.cycles} (gap={args.gap}s)")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
