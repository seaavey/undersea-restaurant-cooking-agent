"""What does fsync'ing the dispatch record of an irreversible action cost?

The durability fix adds one fsync per irreversible dispatch. Irreversible actions
are rare by design — `TAP_MULAI` fires once per round, `CONFIRM_ROUND_END` at most
once — so the cost should be negligible per round. This measures it rather than
asserting it.

Also measures the reversible path, which must NOT have regressed: serves dominate
the journal (129 writes/round measured earlier) and they stay non-durable.
"""
from __future__ import annotations

import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, "/home/seaavey/Projects/mlbb-cooking-agent")

from core.action_journal import ActionJournal  # noqa: E402


def per_call_ms(fn, n=200):
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    return (statistics.median(ts), ts[int(len(ts) * 0.95)], max(ts))


def bench(kind: str, action_type: str) -> float:
    with tempfile.TemporaryDirectory() as td:
        j = ActionJournal(Path(td) / "j.jsonl")
        j.note_intent(f"{kind}#0", action_type)          # warm the fd
        p50, p95, mx = per_call_ms(
            lambda: j.note_dispatched(f"{kind}#1", action_type, ok=True), n=200)
        j.close()
    durable = "fsync" if action_type in {"TAP_MULAI", "CONFIRM_ROUND_END"} else "no fsync"
    print(f"  {action_type:20s} ({durable:8s}) dispatch record: "
          f"p50={p50:.3f} ms  p95={p95:.3f}  max={mx:.3f}")
    return p50


def main() -> int:
    print("dispatch-record append latency, 200 samples each:")
    mulai = bench("mulai", "TAP_MULAI")
    serve = bench("serve", "SERVE_CUSTOMER")
    print()
    print(f"  delta paid per irreversible dispatch: {mulai - serve:.3f} ms")
    print()
    # A round taps Mulai once. Even at the measured per-call cost, and allowing
    # for a round-end confirm, the total is bounded well below one tick (808 ms).
    print(f"  worst realistic per-round cost (2 irreversible dispatches): "
          f"{2 * mulai:.1f} ms")
    print(f"  one scheduler tick, for scale: 808 ms (p50, measured)")
    print()
    if serve > 1.0:
        print(f"  WARNING: reversible dispatch records cost {serve:.3f} ms — they were")
        print("           supposed to stay non-durable. Check the policy default.")
        return 1
    print("  reversible path unchanged (no fsync), as intended.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
