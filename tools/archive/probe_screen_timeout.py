"""Does the screen timing out explain the scrcpy latency tail?

Measured on USB: scrcpy capture-to-decision is p50 ~86 ms but p95 ~2100 ms, with
hundreds of dropped frames, while adb_raw sits flat at ~854 ms. A tail that far out
with a good median is not steady-state streaming behaviour; it looks like the source
stops producing.

The device reports:

    screen_off_timeout           = 60000 ms
    stay_on_while_plugged_in     = 0  (off)

so the display sleeps after one minute regardless of ADB. A sleeping display stops the
encoder, which stalls the FIFO, which stalls the decoder — and `capture()` then waits
out the whole freshness window. That predicts a tail whose period matches the timeout.

This probe samples capture latency for long enough to cross the timeout boundary and
prints the maximum inter-frame gap against the configured timeout, then checks the
device power state at the end. It does not change any device setting: the point is to
measure, not to fix by mutating the user's phone.

Usage: .venv/bin/python tools/archive/probe_screen_timeout.py --serial <serial> --seconds 90
"""
from __future__ import annotations

import argparse
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.screen_capture import ScrcpyStreamCapture  # noqa: E402


def sh(serial: str, *args: str) -> str:
    try:
        out = subprocess.run(["adb", "-s", serial, "shell", *args],
                             capture_output=True, text=True, timeout=20)
        return out.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return ""


def power_state(serial: str) -> dict[str, str]:
    power = sh(serial, "dumpsys", "power")
    window = sh(serial, "dumpsys", "window")
    wake = next((ln.split("=", 1)[1].strip() for ln in power.splitlines()
                 if "mWakefulness=" in ln), "?")
    keyguard = next((ln.split("=", 1)[1].split()[0] for ln in window.splitlines()
                     if "isKeyguardShowing=" in ln), "?")
    return {"wakefulness": wake, "keyguard": keyguard}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", required=True)
    ap.add_argument("--seconds", type=float, default=90.0)
    args = ap.parse_args()

    timeout_ms = sh(args.serial, "settings", "get", "system", "screen_off_timeout")
    stay_on = sh(args.serial, "settings", "get", "global", "stay_on_while_plugged_in")
    print(f"screen_off_timeout={timeout_ms} ms   stay_on_while_plugged_in={stay_on}")
    print(f"power at start: {power_state(args.serial)}")

    cap = ScrcpyStreamCapture(serial=args.serial, width=1612, height=720,
                              startup_timeout=25, max_fps=15)
    gaps: list[float] = []
    try:
        cap.start()
        started = last = time.monotonic()
        while time.monotonic() - started < args.seconds:
            cap.capture()
            now = time.monotonic()
            gaps.append((now - last) * 1000)
            last = now
    finally:
        cap.stop()
        print(f"power at end:   {power_state(args.serial)}")

    body = sorted(gaps[1:])
    if not body:
        print("no samples", file=sys.stderr)
        return 1
    n = len(body)
    print(f"\nsamples={n}  span={args.seconds:.0f}s")
    for p in (50, 90, 95, 99):
        print(f"  gap p{p:<2d} = {body[min(n - 1, int(n * p / 100))]:8.1f} ms")
    print(f"  gap max = {body[-1]:8.1f} ms   mean={statistics.mean(body):7.1f} ms")
    stalls = [g for g in body if g > 1000]
    print(f"  gaps > 1000 ms: {len(stalls)}")

    try:
        limit = int(timeout_ms)
    except ValueError:
        limit = None
    print()
    if limit and body[-1] > limit:
        print(f"  the worst gap ({body[-1]:.0f} ms) exceeds the screen timeout "
              f"({limit} ms):")
        print("  consistent with the display sleeping mid-measurement.")
        return 0
    if stalls:
        print(f"  {len(stalls)} stall(s) over 1 s but below the screen timeout;")
        print("  the timeout does not explain them.")
        return 1
    print("  no stall crossing the timeout window; the timeout does not explain the tail.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
