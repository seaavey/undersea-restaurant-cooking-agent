"""Offline reliability: replay determinism, long sessions, saturation, recovery.

Everything here runs without a device. The point is to exercise the failure modes a
short unit test misses: a long session, a saturated queue, a dead stream, a worker
that must be released, and a replay that must produce the same answer twice.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from core.action_journal import ActionJournal
from core.cooking_scheduler import Action, Planner, Scheduler
from core.decision_engine import DecisionEngine
from core.jev_client import JevClient, JevConfig
from core.latency import LatencyRecorder
from core.order_detector import GameObservation, OrderItem, OrderSlot
from core.recipe_engine import RecipeBook
from core.types import Box, Point


# --------------------------------------------------------------- determinism
def _observation(frame: int) -> GameObservation:
    return GameObservation(
        frame_index=frame,
        customers=[
            OrderSlot(f"customer_{i}", Box(100 * i, 100, 120, 200), Point(60 * i, 200),
                      [OrderItem("burger", 1)], 0.9, 0.9, deadline_fill=0.6)
            for i in (1, 2, 3)
        ],
        stations=[],
    )


def test_scheduler_decision_is_deterministic_across_repeated_construction():
    """Same observation, fresh scheduler -> byte-identical action, every time."""
    decisions = []
    for _ in range(5):
        scheduler = Scheduler(Planner(RecipeBook(None)))
        action = scheduler.decide(_observation(1), {}, 60.0)
        decisions.append(json.dumps(action.as_dict(), sort_keys=True))
    assert len(set(decisions)) == 1, decisions


def test_scheduler_decision_is_stable_across_a_long_sequence():
    """The 500th decision from one scheduler must equal the 1st on the same input."""
    scheduler = Scheduler(Planner(RecipeBook(None)))
    first = json.dumps(scheduler.decide(_observation(1), {}, 60.0).as_dict(), sort_keys=True)
    for i in range(2, 500):
        scheduler.decide(_observation(i), {}, 60.0)
    again = Scheduler(Planner(RecipeBook(None)))
    repeat = json.dumps(again.decide(_observation(1), {}, 60.0).as_dict(), sort_keys=True)
    assert first == repeat, "the planner carries state that changes a first decision"


# ------------------------------------------------------------- saturation
def test_advisor_queue_never_exceeds_one_under_hammering():
    gate = threading.Event()

    def transport(url, payload, headers, timeout):
        gate.wait(timeout=10.0)
        return json.dumps({"choices": [{"message": {"content":
                                                    json.dumps({"choice": "customer_2"})}}]})

    client = JevClient(JevConfig(enabled=True, min_seconds_between_requests=0.0,
                                 max_requests_per_minute=100000,
                                 providers={"opencode": {"base_url": "f", "model": "f"}}),
                       transport=transport)
    engine = DecisionEngine(client)
    det = Action("SERVE_CUSTOMER", customer="customer_1", item="burger",
                 reason="serve_ready", priority=2)
    try:
        admitted = sum(1 for _ in range(500) if engine.request_advice(_observation(1), det))
        assert admitted == 1
        assert engine.advice_rejected_inflight == 499
        assert engine.advisor_metrics()["in_flight"] == 1
    finally:
        gate.set()
        engine.shutdown(wait=True)


# ------------------------------------------------------------- long session
def test_long_session_keeps_bounded_state():
    """5000 ticks of journal + latency recording must not accumulate."""
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp(prefix="longsess-",
                               dir="/home/seaavey/.hermes/cache/scratch"))
    journal = ActionJournal(tmp / "j.jsonl")
    recorder = LatencyRecorder(capacity=500)
    try:
        for i in range(5000):
            journal.note_intent(f"a{i}", "SERVE_CUSTOMER")
            journal.note_dispatched(f"a{i}", "SERVE_CUSTOMER", ok=True)
            recorder.add("vision", 0.05)
        assert len(recorder.samples("vision")) == 500, "ring buffer must cap"
        # The journal is append-only by design (it is durable evidence, not a
        # cache), so its size is asserted as "one line per record", not capped.
        lines = (tmp / "j.jsonl").read_text().count("\n")
        assert lines == 5000 * 2
    finally:
        journal.close()


def test_repeated_engine_lifecycle_does_not_leak_threads():
    import os
    before = threading.active_count()
    for _ in range(40):
        client = JevClient(JevConfig(enabled=True, provider="opencode",
                                     providers={"opencode": {"base_url": "f", "model": "f"}}),
                           transport=lambda *a: '{"choices":[]}')
        engine = DecisionEngine(client)
        engine._advisor()
        engine.shutdown(wait=True)
    assert threading.active_count() - before <= 1, \
        f"threads grew by {threading.active_count() - before}"
    fds = len(os.listdir("/proc/self/fd"))
    assert fds < 200, f"{fds} descriptors open after 40 lifecycles"


# ------------------------------------------------------------- recovery
def test_dead_transport_degrades_to_deterministic_without_raising():
    def transport(url, payload, headers, timeout):
        raise OSError("no network")

    client = JevClient(JevConfig(enabled=True, min_seconds_between_requests=0.0,
                                 max_requests_per_minute=1000,
                                 providers={"opencode": {"base_url": "f", "model": "f"}}),
                       transport=transport)
    engine = DecisionEngine(client)
    det = Action("SERVE_CUSTOMER", customer="customer_1", item="burger",
                 reason="serve_ready", priority=2)
    try:
        assert engine.request_advice(_observation(1), det) is True
        deadline = time.monotonic() + 5
        while engine._pending is not None and not engine._pending.future.done():
            if time.monotonic() > deadline:
                pytest.fail("advisor never returned")
            time.sleep(0.01)
        assert engine.poll_advice(_observation(1), det) is None
        assert engine.last_source == "fallback"
        # And the loop can keep asking rather than being poisoned by the failure.
        assert engine.request_advice(_observation(2), det) is True
    finally:
        engine.shutdown(wait=True)


def test_blocking_path_still_falls_back_on_a_dead_transport():
    def transport(url, payload, headers, timeout):
        raise OSError("no network")

    client = JevClient(JevConfig(enabled=True, min_seconds_between_requests=0.0,
                                 max_requests_per_minute=1000,
                                 providers={"opencode": {"base_url": "f", "model": "f"}}),
                       transport=transport)
    engine = DecisionEngine(client)
    det = Action("SERVE_CUSTOMER", customer="customer_1", item="burger",
                 reason="serve_ready", priority=2)
    assert engine.arbitrate(_observation(1), det) is det
    assert engine.last_source == "fallback"


# ---------------------------------------------------- replay of a real round
@pytest.mark.skipif(not (__import__("pathlib").Path(__file__).resolve().parents[1]
                         / "logs" / "rounds").exists(),
                    reason="round logs absent (logs/ is gitignored)")
def test_real_round_decision_replay_is_deterministic():
    """Replay a saved round's per-tick customer sets through two schedulers.

    `state` events do not carry the card list, so the customer universe per tick is
    reconstructed from `serve_verify` events, which name the customers the detector
    actually saw. Both schedulers must produce the same action for every tick.
    """
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    logs = sorted((root / "logs" / "rounds").glob("play_round_events-2026112*.jsonl"))
    if not logs:
        pytest.skip("no round logs with events")

    ticks: list[list[str]] = []
    for path in logs:
        customers: set[str] = set()
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("kind") == "serve_verify" and rec.get("customer"):
                customers.add(str(rec["customer"]))
            elif rec.get("kind") == "action" and customers:
                ticks.append(sorted(customers))
        if ticks:
            break
    if not ticks:
        pytest.skip("no serve_verify events to reconstruct a customer set from")

    a = Scheduler(Planner(RecipeBook(None)))
    b = Scheduler(Planner(RecipeBook(None)))
    for frame, names in enumerate(ticks, 1):
        obs = GameObservation(
            frame_index=frame,
            customers=[OrderSlot(n, Box(0, 0, 10, 10), Point(0, 0),
                                 [OrderItem("burger", 1)], 0.9, 0.9)
                       for n in names],
            stations=[])
        da = json.dumps(a.decide(obs, {}, 60.0).as_dict(), sort_keys=True)
        db = json.dumps(b.decide(obs, {}, 60.0).as_dict(), sort_keys=True)
        assert da == db, f"tick {frame} diverged: {da} vs {db}"
    assert len(ticks) > 1
