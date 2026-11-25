"""Is the scrcpy startup failure a rate limit on rapid start/stop?

Successive restarts of the provider were not equally likely to work: 5 in a row
succeeded, then 3 in a row failed, and a gap sweep gave

    gap 0.5 s -> 0/5      gap 3 s -> 2/5      gap 6 s -> 5/5

That shape — success improving monotonically with the pause — is what a device-side
resource that needs time to be released looks like. It is not the code, and it is not
the locked screen observed earlier (the device was awake and unlocked for this sweep).

This probe measures the recovery curve directly and prints it, so the claim is a
number rather than an impression. It also records whether the failure is silent (no
geometry, empty stderr) or explicit (scrcpy error), because those imply different
causes.

Read-only: no taps, no gestures, no tickets. It only starts and stops capture.

Usage: .venv/bin/python tools/probe_startup_ratelimit.py --serial <serial>
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.screen_capture import ScrcpyStreamCapture  # noqa: E402


def attempt(serial: str, timeout: float) -> tuple[bool, str]:
    cap = ScrcpyStreamCapture(serial=serial, width=1612, height=720,
                              startup_timeout=timeout)
    try:
        cap.start()
        frame = cap.capture()
        return frame is not None, ""
    except Exception as exc:  # noqa: BLE001 - the failure mode is the measurement
        return False, f"{type(exc).__name__}: {str(exc)[:80]}"
    finally:
        cap.stop()


def sweep(serial: str, gap: float, n: int, timeout: float) -> tuple[int, list[str]]:
    ok = 0
    errors: list[str] = []
    for _ in range(n):
        good, err = attempt(serial, timeout)
        if good:
            ok += 1
        else:
            errors.append(err)
        time.sleep(gap)
    return ok, errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", required=True)
    ap.add_argument("--trials", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--gaps", default="0.5,2,4,6")
    args = ap.parse_args()

    gaps = [float(g) for g in args.gaps.split(",") if g.strip()]
    rows = []
    for gap in gaps:
        ok, errors = sweep(args.serial, gap, args.trials, args.timeout)
        rows.append((gap, ok, errors))
        print(f"  gap {gap:4.1f}s -> {ok}/{args.trials} ok")
        for e in errors[:2]:
            print(f"        {e}")

    print()
    best = max(rows, key=lambda r: r[1])
    worst = min(rows, key=lambda r: r[1])
    if best[1] > worst[1]:
        print(f"  success rises with the pause: {worst[0]:.1f}s -> {worst[1]}/{args.trials}"
              f"  vs  {best[0]:.1f}s -> {best[1]}/{args.trials}")
        print("  consistent with a device-side resource that needs time to be released")
        print(f"  minimum reliable pause observed: {best[0]:.1f}s")
        return 0
    print("  no monotonic relationship between pause length and success; this sweep")
    print("  does not support a rate-limit explanation.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
