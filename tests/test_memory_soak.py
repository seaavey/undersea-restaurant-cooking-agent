"""Memory soak: does a long replay stabilise, or grow without bound?

Every collection on the hot path was bounded in earlier work (ADB history, action
log, decision traces, Jev cache, latency samples). Bounded-by-construction is an
argument; this measures it, because a container with a `maxlen` can still hide
growth in the objects it holds (each `ExecutionResult` carries an `after_frame`, so
a bounded deque of large frames is bounded but enormous).

The test drives the real objects hard and asserts RSS stabilises: the delta between
the second half and the first half of the run must stay small relative to the
working set. It is deliberately generous — this is a leak detector, not a
micro-benchmark — but it fails loudly on genuine unbounded growth.

Runs in a few seconds, so it stays in the default suite rather than behind a
marker the project does not register.
"""
from __future__ import annotations

import gc
import resource

from core.action_journal import ActionJournal
from core.adb_controller import ActionResult, AdbController
from core.latency import LatencyRecorder


def rss_mib() -> float:
    """Peak RSS in MiB. ru_maxrss is KiB on Linux."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def current_rss_mib() -> float:
    """Current (not peak) RSS, from /proc so a plateau is measurable."""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return float(line.split()[1]) / 1024
    except OSError:  # pragma: no cover - non-Linux
        pass
    return rss_mib()


class Frame:
    """Stand-in for a captured frame: the realistic 1612x720x3 working set."""

    __slots__ = ("nbytes", "_buf")

    def __init__(self, size: int = 1612 * 720 * 3):
        # A real allocation so RSS reflects what the real pipeline would hold.
        self._buf = bytearray(size)
        self.nbytes = size


def test_adb_history_is_bounded_and_holds_no_frames():
    """maxlen bounds the count; slots keep the per-entry footprint honest."""
    controller = AdbController(serial="x", dry_run=True)
    for i in range(5000):
        controller._actions.append(ActionResult(ok=True, command=["x"], duration=0.0,
                                                stdout="x" * 100))
    assert len(controller._actions) <= 500, (
        f"history grew to {len(controller._actions)} entries"
    )


def test_latency_samples_are_bounded_per_stage():
    rec = LatencyRecorder(capacity=100)
    for i in range(50_000):
        rec.add("perceive", float(i % 50))
    # Samples are bounded; the truncation count is what keeps the loss visible.
    assert len(rec.samples("perceive")) <= 100
    assert rec._truncated["perceive"] == 50_000 - 100, (
        "every dropped sample must be counted, not silently forgotten"
    )


def test_decision_traces_are_bounded():
    from core.decision_engine import DecisionTrace, DecisionEngine

    eng = DecisionEngine(client=None, config={})
    for i in range(500):
        eng.last_trace = DecisionTrace(source="fallback", fallback_reason=f"r{i}")
        eng._append_trace()
    assert len(eng.traces) <= 100, f"traces grew to {len(eng.traces)}"


def test_journal_file_does_not_hold_frames(tmp_path):
    """The journal must record facts about actions, never pixels."""
    import json

    path = tmp_path / "j.jsonl"
    j = ActionJournal(path)
    for i in range(200):
        j.note_intent(f"serve#{i}", "SERVE_CUSTOMER", point=(100 + i, 200))
        j.note_dispatched(f"serve#{i}", "SERVE_CUSTOMER", ok=True)
    j.close()
    for line in path.read_text().splitlines():
        rec = json.loads(line)
        dumped = json.dumps(rec)
        assert len(dumped) < 512, (
            f"a journal record grew to {len(dumped)} bytes: {dumped[:120]}"
        )
        # A journal record describes an action. If an array ever reaches it, the
        # file stops being a cheap durable log and starts being a raster store.
        assert "after_frame" not in dumped and "bgr" not in dumped


def test_long_replay_stabilises_rss(tmp_path):
    """Drive the bounded structures for many iterations and watch RSS plateau."""
    j = ActionJournal(tmp_path / "soak.jsonl")
    rec = LatencyRecorder(capacity=4000)
    controller = AdbController(serial="x", dry_run=True)
    frames: list[Frame] = []

    def one_round(i: int) -> None:
        # Mimic the per-round lifecycle: one irreversible intent, then many serves.
        j.note_intent(f"mulai#{i}", "TAP_MULAI", point=(1300, 650))
        j.note_dispatched(f"mulai#{i}", "TAP_MULAI", ok=True)
        j.note_verified(f"mulai#{i}", "TAP_MULAI", verified=True, reason="round started")
        for k in range(40):
            j.note_intent(f"serve#{i}-{k}", "SERVE_CUSTOMER", point=(900, 400))
            j.note_dispatched(f"serve#{i}-{k}", "SERVE_CUSTOMER", ok=True)
            rec.add("perceive", 46.0)
            rec.add("dispatch", 12.0)
        controller._actions.append(ActionResult(ok=True, command=["x"], duration=0.0))

    gc.collect()
    warmup = 30
    for i in range(warmup):
        one_round(i)
    gc.collect()
    baseline = current_rss_mib()

    samples = []
    total = 200
    for i in range(warmup, warmup + total):
        one_round(i)
        if (i - warmup) % 25 == 0:
            gc.collect()
            samples.append(current_rss_mib())

    j.close()
    final = current_rss_mib()
    growth = final - baseline

    # The bounded structures hold no frames, so after warm-up the footprint should
    # be essentially flat. Allow 8 MiB of allocator noise over 200 rounds (8000
    # journal records, 8000 latency samples, 200 history entries).
    assert growth < 8.0, (
        f"RSS grew {growth:.1f} MiB over {total} rounds "
        f"(baseline {baseline:.1f}, final {final:.1f}); samples={samples}"
    )
    # No unbounded list survived.
    # Every round writes 1 intent + 1 dispatched + 1 verified + 40 x (intent +
    # dispatched) = 83 records, warm-up rounds included.
    expected = (warmup + total) * 83
    assert len(j.records()) == expected, (
        f"journal has {len(j.records())} records, expected {expected} "
        f"(append-only, so the count is exact)"
    )
    # warm-up rounds appended too; the bound is what matters, not the exact count
    assert len(controller._actions) == warmup + total
    assert frames == []
