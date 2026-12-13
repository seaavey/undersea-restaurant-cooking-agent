"""End-to-end A/B: does `-fps_mode passthrough` help the real provider?

The pipe-level probe showed default fps_mode duplicating frames (dup up to 206 in 5 s)
with an unstable decode rate, and passthrough flat. That is suggestive, not decisive:
what matters is what the *provider* delivers to the vision stage — frames per second
that are actually new, capture-to-decision latency, and CPU per delivered frame.

Duplicated frames are the specific worry. A duplicate is a full 1600x720 array that
`publish()` adopts and the detector processes again for zero new information, so it
spends CPU and a detection slot to learn what the previous frame already said.

This drives ScrcpyStreamCapture twice, once with each decoder argv, and reports:

  * frames published, and the FPS the consumer sees;
  * distinct frames by cheap fingerprint, so duplication is measured at the consumer
    rather than inferred from ffmpeg's own counter;
  * captured-at spacing (the buffer's own timeline) to show duplication bursts;
  * process CPU time / delivered distinct frame.

Measurement only: the provider is patched in-process for the second arm, nothing on
disk changes.
"""
from __future__ import annotations

import argparse
import hashlib
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from core.screen_capture import ScrcpyStreamCapture  # noqa: E402

SERIAL_DEFAULT = "adb-10608373C6104128-BhnWQJ._adb-tls-connect._tcp"


def fingerprint(frame) -> str:
    """Cheap content hash: stride-sampled pixels, so equal frames hash equal.

    A full 3.4 MB sha256 per frame would dominate the measurement it is part of.
    """
    arr = frame.bgr if frame.bgr is not None else np.zeros((1, 1, 3), np.uint8)
    sample = arr[::37, ::41].tobytes()
    return hashlib.blake2b(sample, digest_size=8).hexdigest()


def run(serial: str, passthrough: bool, seconds: float) -> dict:
    capture = ScrcpyStreamCapture(serial=serial, width=1612, height=720,
                                  startup_timeout=25, max_fps=15)
    if passthrough:
        original = capture.build_decoder_command

        def with_passthrough() -> list[str]:
            argv = original()
            # `-fps_mode` is an OUTPUT option: it must sit after `-i <source>` and
            # before the output format flags, or ffmpeg exits with zero frames.
            i = argv.index("pipe:1")
            return argv[:i] + ["-fps_mode", "passthrough"] + argv[i:]

        capture.build_decoder_command = with_passthrough  # type: ignore[method-assign]

    marks: list[float] = []
    prints: list[str] = []
    cpu0 = _cpu_seconds()
    try:
        capture.start()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            frame = capture.capture()
            if frame is None:
                continue
            marks.append(time.monotonic())
            prints.append(fingerprint(frame))
    finally:
        cpu1 = _cpu_seconds()
        capture.stop()

    distinct = len(set(prints))
    total = len(prints)
    gaps = [b - a for a, b in zip(marks, marks[1:])]
    return {
        "total": total,
        "distinct": distinct,
        "dup_ratio": (1 - distinct / total) if total else None,
        "fps": total / seconds,
        "distinct_fps": distinct / seconds,
        "gap_p50": statistics.median(gaps) * 1000 if gaps else None,
        "gap_max": max(gaps) * 1000 if gaps else None,
        "cpu_s": cpu1 - cpu0,
        "cpu_per_distinct_ms": ((cpu1 - cpu0) / distinct * 1000) if distinct else None,
    }


def _cpu_seconds() -> float:
    """>=0 if this process has exited. Used to bound the startup-wait when a stream\
    dies immediately."""
    import os
    try:
        with open("/proc/self/stat", encoding="utf-8") as fh:
            parts = fh.read().rsplit(")", 1)[1].split()
        return (float(parts[11]) + float(parts[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return 0.0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", default=SERIAL_DEFAULT)
    ap.add_argument("--seconds", type=float, default=12.0)
    ap.add_argument("--reps", type=int, default=2)
    args = ap.parse_args()

    results: dict[str, list[dict]] = {"default": [], "passthrough": []}
    for rep in range(args.reps):
        for label, passthrough in (("default", False), ("passthrough", True)):
            try:
                r = run(args.serial, passthrough, args.seconds)
            except Exception as exc:  # noqa: BLE001 - startup can fail; that is data
                print(f"  {label:12s} rep{rep}: FAILED {type(exc).__name__}: {str(exc)[:70]}")
                continue
            results[label].append(r)
            print(f"  {label:12s} rep{rep}: frames={r['total']:4d} distinct={r['distinct']:4d} "
                  f"dup={100*(r['dup_ratio'] or 0):4.1f}% fps={r['fps']:5.1f} "
                  f"distinct_fps={r['distinct_fps']:5.1f} gap_p50={r['gap_p50'] or 0:6.1f}ms "
                  f"cpu/distinct={r['cpu_per_distinct_ms'] or 0:6.1f}ms")

    print()
    for label, rs in results.items():
        if not rs:
            print(f"  {label:12s} no successful runs")
            continue
        dup = statistics.mean((r["dup_ratio"] or 0) for r in rs) * 100
        dfps = statistics.mean(r["distinct_fps"] for r in rs)
        cpu = statistics.mean((r["cpu_per_distinct_ms"] or 0) for r in rs)
        print(f"  {label:12s} mean dup={dup:4.1f}%  mean distinct_fps={dfps:5.1f}  "
              f"mean cpu/new-frame={cpu:6.1f}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
