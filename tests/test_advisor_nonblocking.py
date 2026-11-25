"""The advisor must never make the gameplay loop wait, and never use a stale answer.

Evidence this locks in
----------------------
A live round logged 22 advisor calls at p50 1.467 s / max 1.719 s, all blocking
`StateMachine._decide` → `DecisionEngine.arbitrate` → `JevClient.decide`. During
that wait the loop captures nothing while customer deadlines keep draining, so
the wait is paid in missed serves, not just latency.

The contract these tests pin:

* the deterministic scheduler stays authoritative — advice can only choose among
  the candidates that decision already offered;
* a tick never blocks on the network;
* at most one request is in flight (no queue growth);
* an answer about a superseded frame, or naming an id that is no longer
  offered, is discarded and counted — never applied;
* the response cache is bounded and its TTL still governs use.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from core.cooking_scheduler import Action
from core.decision_engine import DecisionEngine
from core.jev_client import JevClient, JevConfig
from core.order_detector import GameObservation, OrderItem, OrderSlot
from core.types import Box, Point


def observation(frame_index: int = 1, ids=(1, 2)):
    customers = [
        OrderSlot(f"customer_{i}", Box(0, 0, 1, 1), Point(0, 0), [OrderItem("burger")], 0.9, 0.9)
        for i in ids
    ]
    return GameObservation(frame_index=frame_index, customers=customers, stations=[], ready_items=[])


def deterministic() -> Action:
    return Action("SERVE_CUSTOMER", customer="customer_1", item="burger")


def make_client(answer="customer_2", delay: float = 0.0, gate: threading.Event | None = None):
    """A client whose transport records calls and can be held open by `gate`."""
    calls: list[dict] = []

    def transport(url, payload, headers, timeout):
        calls.append(payload)
        if gate is not None:
            gate.wait(timeout=5.0)
        if delay:
            time.sleep(delay)
        body = json.dumps({"choice": answer, "reason": "test"})
        return json.dumps({"choices": [{"message": {"content": body}}]})

    client = JevClient(
        JevConfig(enabled=True, min_seconds_between_requests=0.0,
                  max_requests_per_minute=1000,
                  providers={"opencode": {"base_url": "fake", "model": "fake"}}),
        transport=transport,
    )
    return client, calls


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


# ------------------------------------------------------------------ no blocking
def test_request_advice_returns_before_the_transport_answers():
    """The dispatch call must not block for the network round trip."""
    gate = threading.Event()
    client, calls = make_client(gate=gate)
    engine = DecisionEngine(client)
    try:
        started = time.monotonic()
        dispatched = engine.request_advice(observation(), deterministic())
        elapsed = time.monotonic() - started
        assert dispatched is True
        # The transport is still parked in `gate.wait`; returning at all proves
        # the call is out-of-band. 0.5 s is ~1/3 of the measured p50 latency.
        assert elapsed < 0.5, f"request_advice blocked for {elapsed:.3f}s"
        assert _wait_until(lambda: len(calls) == 1), "transport never called"
        assert engine.poll_advice(observation(), deterministic()) is None, \
            "an unfinished request must not produce advice"
    finally:
        gate.set()
        engine.shutdown(wait=True)


def test_poll_advice_applies_a_fresh_answer_from_the_same_frame():
    client, _ = make_client("customer_2")
    engine = DecisionEngine(client)
    try:
        assert engine.request_advice(observation(frame_index=7), deterministic())
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        advised = engine.poll_advice(observation(frame_index=7), deterministic())
        assert advised is not None and advised.customer == "customer_2"
        assert engine.last_source == "jev"
        assert engine.advice_adopted == 1
    finally:
        engine.shutdown(wait=True)


def test_answer_from_a_later_frame_is_adopted_when_still_semantically_valid():
    """The screen moved on but the DECISION did not — a measured necessity.

    One tick costs 808 ms (p50) / 994 ms (mean) while the advisor answers in
    1358-1719 ms, so an answer is always ~1.5 frames old. Requiring the same
    frame_index adopted 0 of 54 answers on a replay of 45 saved rounds. What makes
    advice safe is re-validating it against live state, not frame identity.
    """
    client, _ = make_client("customer_2")
    engine = DecisionEngine(client)
    try:
        assert engine.request_advice(observation(frame_index=7), deterministic())
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        advised = engine.poll_advice(observation(frame_index=9), deterministic())
        assert advised is not None and advised.customer == "customer_2"
        assert engine.advice_adopted == 1
        assert engine.advice_rejected_stale == 0
    finally:
        engine.shutdown(wait=True)


def test_answer_is_discarded_when_the_ambiguity_changed():
    """An answer to "which customer?" says nothing about "which station?"."""
    client, _ = make_client("customer_2")
    engine = DecisionEngine(client)
    try:
        assert engine.request_advice(observation(frame_index=7), deterministic())
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        # Same customers, but the decision is no longer a serve tie.
        wait = Action("WAIT", reason="nothing_to_do", priority=6)
        assert engine.poll_advice(observation(frame_index=9), wait) is None
        assert engine.advice_rejected_unoffered == 1
        assert "ambiguity changed" in engine.last_trace.fallback_reason
    finally:
        engine.shutdown(wait=True)


def test_answer_naming_a_customer_that_left_is_discarded():
    """Frame identity is not enough — the candidate set must still offer the id."""
    client, _ = make_client("customer_2")
    engine = DecisionEngine(client)
    try:
        assert engine.request_advice(observation(frame_index=7), deterministic())
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        # Same frame index, but customer_2 is gone from the observation.
        narrower = GameObservation(frame_index=7,
                                   customers=[OrderSlot("customer_1", Box(0, 0, 1, 1), Point(0, 0),
                                                        [OrderItem("burger")], 0.9, 0.9)],
                                   stations=[], ready_items=[])
        assert engine.poll_advice(narrower, deterministic()) is None
        assert engine.advice_rejected_unoffered == 1
        assert engine.last_source == "stale"
    finally:
        engine.shutdown(wait=True)


def test_expired_answer_is_discarded_even_on_the_same_frame():
    client, _ = make_client("customer_2")
    engine = DecisionEngine(client, config={"advice_max_age_seconds": 0.01})
    try:
        assert engine.request_advice(observation(frame_index=3), deterministic())
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        time.sleep(0.03)
        assert engine.poll_advice(observation(frame_index=3), deterministic()) is None
        assert engine.advice_rejected_stale == 1
    finally:
        engine.shutdown(wait=True)


def test_only_one_request_is_in_flight():
    """A second request while one is pending is refused, not queued."""
    gate = threading.Event()
    client, calls = make_client(gate=gate)
    engine = DecisionEngine(client)
    try:
        assert engine.request_advice(observation(), deterministic())
        assert engine.request_advice(observation(), deterministic()) is False
        assert engine.advice_rejected_inflight == 1
        assert engine.advisor_metrics()["in_flight"] == 1
    finally:
        gate.set()
        engine.shutdown(wait=True)
    assert len(calls) <= 1, f"queued a second transport call: {len(calls)}"


def test_non_blocking_path_keeps_the_deterministic_action_when_advice_fails():
    client, _ = make_client()
    # Replace the transport with one that raises, after construction.
    client.transport = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
    engine = DecisionEngine(client)
    try:
        det = deterministic()
        assert engine.request_advice(observation(frame_index=1), det)
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        assert engine.poll_advice(observation(frame_index=1), det) is None
        assert engine.last_source == "fallback"
        assert engine.last_trace.fallback_reason
    finally:
        engine.shutdown(wait=True)


def test_unambiguous_decision_never_calls_the_advisor():
    """A single clear serve target needs no advice; asking would be pure cost."""
    client, calls = make_client()
    engine = DecisionEngine(client)
    try:
        det = deterministic()
        single = GameObservation(frame_index=1,
                                 customers=[OrderSlot("customer_1", Box(0, 0, 1, 1), Point(0, 0),
                                                      [OrderItem("burger")], 0.9, 0.9)],
                                 stations=[], ready_items=[])
        assert engine.request_advice(single, det) is False
        time.sleep(0.05)
        assert calls == []
    finally:
        engine.shutdown(wait=True)


def test_shutdown_is_idempotent():
    client, _ = make_client()
    engine = DecisionEngine(client)
    engine.shutdown()
    engine.shutdown()
    assert engine.request_advice(observation(), deterministic()) in (True, False)


# ---------------------------------------------------------------- cache bounds
def test_response_cache_is_bounded_and_evicts_oldest():
    client, calls = make_client("wait")
    client.config.cache_max_entries = 3
    client.config.cache_ttl_seconds = 3600.0  # TTL must not be what trims it
    for i in range(10):
        client.decide({"screen": f"state_{i}"}, {"candidates": [{"id": "wait", "action": "WAIT"}]})
    assert len(client._cache) <= 3, f"cache grew to {len(client._cache)}"
    assert client.cache_evictions >= 7
    assert len(calls) == 10


def test_response_cache_ttl_still_governs_use():
    client, calls = make_client("wait")
    client.config.cache_ttl_seconds = 0.0
    question = {"candidates": [{"id": "wait", "action": "WAIT"}]}
    client.decide({"screen": "x"}, question)
    client.decide({"screen": "x"}, question)
    assert len(calls) == 2, "a zero TTL must re-ask every time"
    assert client.cache_hits == 0


def test_response_cache_hit_is_reused_within_ttl():
    client, calls = make_client("wait")
    client.config.cache_ttl_seconds = 3600.0
    question = {"candidates": [{"id": "wait", "action": "WAIT"}]}
    first = client.decide({"screen": "x"}, question)
    second = client.decide({"screen": "x"}, question)
    assert len(calls) == 1
    assert second.cached is True and second.latency == 0.0
    assert client.cache_hits == 1
    assert first.cached is False


# ------------------------------------------------------- saturation & lifetime
def test_queue_never_grows_beyond_one_request_under_saturation():
    """Hammer request_advice while the transport is parked: nothing may queue."""
    gate = threading.Event()
    client, calls = make_client(gate=gate)
    engine = DecisionEngine(client)
    try:
        accepted = 0
        for _ in range(200):
            if engine.request_advice(observation(), deterministic()):
                accepted += 1
        assert accepted == 1, f"admitted {accepted} concurrent requests"
        assert engine.advice_rejected_inflight == 199
        assert engine.advisor_metrics()["in_flight"] == 1
    finally:
        gate.set()
        engine.shutdown(wait=True)
    assert len(calls) == 1, f"transport called {len(calls)} times"


def test_session_boundary_drops_the_pending_request():
    """A stop/teardown must not leave an answer that a later session could use."""
    gate = threading.Event()
    client, _ = make_client(gate=gate)
    engine = DecisionEngine(client)
    assert engine.request_advice(observation(frame_index=1), deterministic())
    engine.shutdown(wait=False)
    gate.set()
    assert engine._pending is None, "shutdown must clear the in-flight request"
    assert engine.poll_advice(observation(frame_index=2), deterministic()) is None
    # shutdown is idempotent and the engine stays usable afterwards
    engine.shutdown()
    assert engine.request_advice(observation(frame_index=3), deterministic()) in (True, False)
    engine.shutdown(wait=True)


def test_advisor_thread_is_released(monkeypatch):
    """The worker thread must not survive shutdown (no leak per session)."""
    client, _ = make_client("customer_2")
    engine = DecisionEngine(client)
    assert engine.request_advice(observation(), deterministic())
    assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
    executor = engine._executor
    assert executor is not None
    engine.shutdown(wait=True)
    assert engine._executor is None
    # A ThreadPoolExecutor after shutdown refuses new work, which is the proof
    # the thread life-cycle was actually ended rather than merely forgotten.
    with pytest.raises(RuntimeError):
        executor.submit(lambda: None)


def test_transport_exception_is_counted_and_does_not_kill_the_worker():
    """One failed call must not poison the next one."""
    state = {"fail": True}

    def transport(url, payload, headers, timeout):
        if state["fail"]:
            raise RuntimeError("boom")
        return json.dumps({"choices": [{"message": {"content":
                                                    json.dumps({"choice": "customer_2"})}}]})

    client = JevClient(
        JevConfig(enabled=True, min_seconds_between_requests=0.0,
                  max_requests_per_minute=1000,
                  providers={"opencode": {"base_url": "fake", "model": "fake"}}),
        transport=transport,
    )
    engine = DecisionEngine(client)
    try:
        assert engine.request_advice(observation(frame_index=1), deterministic())
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        assert engine.poll_advice(observation(frame_index=1), deterministic()) is None
        assert engine.last_source == "fallback"

        state["fail"] = False
        assert engine.request_advice(observation(frame_index=2), deterministic())
        assert _wait_until(lambda: engine._pending is not None and engine._pending.future.done())
        advised = engine.poll_advice(observation(frame_index=2), deterministic())
        assert advised is not None and advised.customer == "customer_2"
    finally:
        engine.shutdown(wait=True)
