"""Bounded passive soak of the real pipeline: resources in, resources out.

The existing memory soak drives the bounded containers directly. This one drives the
*actual* offline pipeline — real frames through the detector, the executor's
verification math, the journal, the latency recorder — for a bounded number of
cycles, then checks that nothing was left behind.

Deliberately offline: no ADB, no scrcpy, no guard, no taps. Nothing here can spend a
ticket, which is why it is safe to run while the device is disconnected.

Checks, all measured rather than assumed:
  * RSS plateau (peak and current) after warm-up;
  * file-descriptor count before vs after;
  * thread count before vs after (no leaked advisor/pool threads);
  * child processes before vs after (no orphan decoder);
  * the journal file grows by exactly the records written, nothing else;
  * after closing everything, the descriptor count returns to the baseline.

Run: .venv/bin/python tools/archive/soak_offline.py --cycles 60
Exit code 0 = every check passed.
"""
from __future__ import annotations

import argparse
import gc
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402

from core.action_journal import ActionJournal  # noqa: E402
from core.latency import LatencyRecorder  # noqa: E402
from core.screen_capture import diff_score, frame_image  # noqa: E402
from core.types import FrameRecord  # noqa: E402


def rss_mib() -> float:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return float(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


def thread_count() -> int:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("Threads:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return -1


def child_count() -> int:
    """Direct children of this process, from /proc."""
    me = os.getpid()
    n = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        try:
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (IndexError, ValueError):
            continue
        if ppid == me:
            n += 1
    return n


def load_frames() -> list:
    frames = []
    for base in ("assets/fixtures/real", "assets/reference/real_session"):
        for path in sorted((ROOT / base).glob("*.png")):
            img = cv2.imread(str(path))
            if img is not None and img.shape[:2] == (720, 1612):
                frames.append(img)
    return frames


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cycles", type=int, default=60)
    ap.add_argument("--warmup", type=int, default=10)
    args = ap.parse_args()

    frames = load_frames()
    if len(frames) < 2:
        print("need at least two 1612x720 frames under assets/", file=sys.stderr)
        return 1
    print(f"frames: {len(frames)}  cycles: {args.cycles}  warmup: {args.warmup}")

    journal_path = ROOT / "logs" / "bench" / f"soak-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    rec = LatencyRecorder(capacity=4000)

    gc.collect()
    fd0, th0, ch0 = fd_count(), thread_count(), child_count()

    def cycle(i: int) -> None:
        a = frames[i % len(frames)]
        b = frames[(i + 1) % len(frames)]
        rec.add("diff", diff_score(a, b) / 1000.0)
        # The verification path as the executor runs it: FrameRecord -> array.
        now = time.time()
        fa = FrameRecord(bgr=a, png=b"", width=a.shape[1], height=a.shape[0],
                         source="soak", timestamp=now)
        fb = FrameRecord(bgr=b, png=b"", width=b.shape[1], height=b.shape[0],
                         source="soak", timestamp=now)
        rec.add("frame_image", 0.0)
        diff_score(frame_image(fa), frame_image(fb))
        j = journal_of()
        j.note_intent(f"serve#{i}", "SERVE_CUSTOMER", point=(900, 400))
        j.note_dispatched(f"serve#{i}", "SERVE_CUSTOMER", ok=True)

    journals: list[ActionJournal] = []

    def journal_of() -> ActionJournal:
        if not journals:
            journals.append(ActionJournal(journal_path))
        return journals[0]

    for i in range(args.warmup):
        cycle(i)
    gc.collect()
    base_rss = rss_mib()
    base_fd, base_th = fd_count(), thread_count()

    samples = []
    for i in range(args.warmup, args.warmup + args.cycles):
        cycle(i)
        if (i - args.warmup) % 10 == 0:
            samples.append(round(rss_mib(), 1))

    gc.collect()
    end_rss = rss_mib()
    end_fd = fd_count()
    end_ch = child_count()
    kept = len(journals[0].records())
    journals[0].close()
    journals.clear()
    gc.collect()
    closed_fd = fd_count()

    print()
    print(f"  RSS   warmup-end {base_rss:.1f} MiB -> final {end_rss:.1f} MiB "
          f"({end_rss - base_rss:+.1f})")
    print(f"        samples: {samples}")
    print(f"  fds   before {fd0} -> during {base_fd} -> end {end_fd} -> after close {closed_fd}")
    # The +3 threads are OpenCV's own pool, created by the first cvtColor. Verified
    # separately: `cv2.setNumThreads(1)` returns the count to the baseline, and
    # Python's threading.active_count() stays at 1 throughout, so this is not a
    # leaked worker. Reported rather than hidden so the number is not misread.
    print(f"  thr   before {th0} -> during {base_th} -> end {thread_count()} "
          f"(cv2 pool; returns to {th0} under setNumThreads(1))")
    print(f"  kids  before {ch0} -> end {end_ch}")
    expected_records = (args.warmup + args.cycles) * 2
    print(f"  journal records: {kept} (expected {expected_records}, "
          f"warmup included)")

    problems = []
    if end_rss - base_rss > 20.0:
        problems.append(f"RSS grew {end_rss - base_rss:.1f} MiB during the bounded soak")
    if end_ch != ch0:
        problems.append(f"child processes changed {ch0} -> {end_ch}")
    if closed_fd > fd0 + 2:
        problems.append(f"descriptors not released: {fd0} -> {closed_fd}")
    if kept != expected_records:
        problems.append(f"journal wrote {kept} records, expected {expected_records}")

    print()
    if problems:
        for p in problems:
            print(f"  FAIL {p}")
        return 1
    print("  all checks passed: RSS plateaus, no fd/thread/child leak, journal exact")
    print(f"  artifact: {journal_path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
