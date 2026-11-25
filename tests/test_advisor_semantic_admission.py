"""Advisor admission: an id match is not enough, the action must be rebuilt live.

The advisor answers ~1.5 ticks after the question, always. So by the time an
answer arrives the observation it was asked about is gone, and the only reason
applying it can be safe is that the *decision* is re-derived from the observation
in hand before anything executes.

A candidate id is a slot name, not a promise about the slot's contents. `customer_2`
can be "wants a burger" when the question is sent and "wants a soda" when the answer
arrives — the game reuses cards. Adopting on the id alone would return the *stale*
Action object built from the old observation, carrying the old dish and the old
target, and the executor would send a gesture derived from a screen that no longer
exists.

These tests pin that, and count the two things an adoption rate cannot distinguish:
agreement with the scheduler versus an actual change of choice.
"""

from __future__ import annotations

import threading
import time

import pytest

from core.cooking_scheduler import Action
from core.decision_engine import DecisionEngine
from core.jev_client import JevClient, JevConfig, JevResponse
from core.order_detector import GameObservation, OrderItem, OrderSlot, StationSlot
from core.types import Box, Point


# ------------------------------------------------------------------- helpers
def order_slot(cid: str, food: str, quantity: int = 1, confidence: float = 0.9) -> OrderSlot:
    return OrderSlot(cid, Box(0, 0, 10, 10), Point(5, 5),
                     [OrderItem(food, quantity)], confidence, confidence)


def observation(dish_by_customer: dict[str, str], frame_index: int = 0,
                stations: list[StationSlot] | None = None) -> GameObservation:
    return GameObservation(
        frame_index=frame_index,
        customers=[order_slot(cid, food) for cid, food in dish_by_customer.items()],
        stations=stations or [],
        ready_items=[],
    )


def serve(item: str = "burger", customer: str = "customer_1") -> Action:
    return Action("SERVE_CUSTOMER", target_id=customer, customer=customer,
                  item=item, reason="test", priority=2)


def engine_with(choice: str, delay: float = 0.0, **cfg) -> DecisionEngine:
    def transport(url, payload, headers, timeout):
        if delay:
            time.sleep(delay)
        import json
        body = json.dumps({"choice": choice, "reason": "fake"})
        return json.dumps({"choices": [{"message": {"content": body}}]})

    client = JevClient(
        JevConfig(enabled=True, min_seconds_between_requests=0,
                  providers={"opencode": {"base_url": "fake", "model": "fake"}}),
        transport=transport,
    )
    return DecisionEngine(client=client, config=cfg)


def answer_arrives(eng: DecisionEngine, timeout: float = 5.0) -> None:
    """Wait for the in-flight advisor call to finish, without blocking the loop."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = eng._pending
        if pending is not None and pending.future.done():
            return
        time.sleep(0.005)
    raise AssertionError("the advisor call never completed")


# --------------------------------------------------------------------- tests
def test_the_action_is_rebuilt_from_the_live_observation_not_the_stored_payload():
    """The candidate id survives; the state behind it does not.

    The card stays a burger order, so the candidate stays offered — but the
    detector's confidence in it collapses from 0.9 to 0.35. The rebuilt Action
    must carry 0.35. A stale payload would still say 0.9 and the scheduler would
    commit to a gesture on evidence that no longer exists.
    """
    eng = engine_with("customer_2")
    before = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(before, serve("burger", "customer_1")) is True
    answer_arrives(eng)

    now = GameObservation(
        frame_index=2,
        customers=[order_slot("customer_1", "burger", confidence=0.9),
                   order_slot("customer_2", "burger", confidence=0.35)],
        stations=[], ready_items=[],
    )
    action = eng.poll_advice(now, serve("burger", "customer_1"))

    assert action is not None, "the id is still offered, so the answer is admissible"
    assert action.customer == "customer_2"
    assert action.confidence == pytest.approx(0.35), (
        "the adopted action must carry the confidence the detector reports NOW; "
        f"got {action.confidence!r}, which is the stale payload from the request"
    )


def test_a_departed_customer_invalidates_the_answer():
    eng = engine_with("customer_2")
    before = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(before, serve("burger", "customer_1")) is True
    answer_arrives(eng)

    now = observation({"customer_1": "burger"}, frame_index=2)
    assert eng.poll_advice(now, serve("burger", "customer_1")) is None
    assert eng.advice_rejected_unoffered == 1
    assert eng.advice_adopted == 0


def test_a_cleared_order_invalidates_the_answer():
    """customer_2 is still on screen but no longer wants this dish."""
    eng = engine_with("customer_2")
    before = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(before, serve("burger", "customer_1")) is True
    answer_arrives(eng)

    now = observation({"customer_1": "burger", "customer_2": "soda"}, frame_index=2)
    # The deterministic decision still serves a burger, and customer_2 no longer
    # has a burger outstanding, so customer_2 is not an offered candidate.
    assert eng.poll_advice(now, serve("burger", "customer_1")) is None
    # Only customer_1 still wants a burger, so the choice is no longer even
    # ambiguous: the answer is rejected before the candidate check. Either gate
    # rejecting it is correct; what matters is that no action is returned.
    assert eng.advice_adopted == 0
    assert "no longer offered" in eng.last_trace.fallback_reason or \
           "ambiguity changed" in eng.last_trace.fallback_reason


def test_the_ambiguity_must_be_the_same_question():
    eng = engine_with("customer_2")
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    answer_arrives(eng)

    other = Action("START_COOKING", target_id="station:fryer", item="fries",
                   station="fryer", reason="test", priority=4)
    assert eng.poll_advice(obs, other) is None


def test_an_expired_answer_is_rejected_even_when_still_valid():
    eng = engine_with("customer_2", advice_max_age_seconds=-1.0)
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    answer_arrives(eng)
    assert eng.poll_advice(obs, serve("burger", "customer_1")) is None
    assert eng.advice_rejected_stale == 1


def test_agreement_with_the_scheduler_is_counted_separately_from_adoption():
    """A high adoption rate must not be read as a high usefulness rate."""
    eng = engine_with("customer_1")          # same candidate the scheduler picked
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    answer_arrives(eng)

    action = eng.poll_advice(obs, serve("burger", "customer_1"))
    assert action is not None and action.customer == "customer_1"
    metrics = eng.advisor_metrics()
    assert metrics["adopted"] == 1
    assert metrics["agreed_with_scheduler"] == 1, (
        "picking the candidate the scheduler already picked is agreement, not an "
        "improvement over it"
    )


def test_a_different_pick_is_not_counted_as_agreement():
    eng = engine_with("customer_2")
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    answer_arrives(eng)

    assert eng.poll_advice(obs, serve("burger", "customer_1")) is not None
    metrics = eng.advisor_metrics()
    assert metrics["adopted"] == 1
    assert metrics["agreed_with_scheduler"] == 0


def test_only_one_request_is_ever_in_flight():
    eng = engine_with("customer_2", delay=0.5)
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    for _ in range(20):
        assert eng.request_advice(obs, serve("burger", "customer_1")) is False
    assert eng.advice_rejected_inflight == 20
    eng.shutdown(wait=True)


def test_a_transport_failure_falls_back_and_keeps_the_loop_alive():
    def boom(url, payload, headers, timeout):
        raise RuntimeError("network down")

    client = JevClient(
        JevConfig(enabled=True, min_seconds_between_requests=0,
                  providers={"opencode": {"base_url": "fake", "model": "fake"}}),
        transport=boom,
    )
    eng = DecisionEngine(client=client, config={})
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    answer_arrives(eng)
    assert eng.poll_advice(obs, serve("burger", "customer_1")) is None
    assert eng.last_source == "fallback"


def test_a_session_boundary_discards_an_in_flight_answer():
    """shutdown() must drop the pending request, not leak it into the next round."""
    eng = engine_with("customer_2", delay=0.3)
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    eng.shutdown(wait=False)
    assert eng._pending is None
    assert eng.poll_advice(obs, serve("burger", "customer_1")) is None
    # A request after shutdown must still work: the executor is recreated lazily.
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    eng.shutdown(wait=True)


def test_shutdown_is_idempotent():
    eng = engine_with("customer_2")
    eng.shutdown()
    eng.shutdown()
    eng.shutdown()


def test_concurrent_requests_admit_exactly_one():
    """The in-flight guard bounds network cost, so it must hold under threads."""
    eng = engine_with("customer_2", delay=0.3)
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    admitted: list[bool] = []
    lock = threading.Lock()

    def attempt():
        ok = eng.request_advice(obs, serve("burger", "customer_1"))
        with lock:
            admitted.append(ok)

    threads = [threading.Thread(target=attempt) for _ in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert admitted.count(True) == 1, (
        f"expected exactly one admission, got {admitted.count(True)}"
    )
    eng.shutdown(wait=True)


def test_polling_before_the_answer_is_ready_yields_nothing():
    eng = engine_with("customer_2", delay=0.4)
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    assert eng.request_advice(obs, serve("burger", "customer_1")) is True
    assert eng.poll_advice(obs, serve("burger", "customer_1")) is None
    eng.shutdown(wait=True)


def test_polling_with_no_request_pending_is_a_no_op():
    eng = engine_with("customer_2")
    obs = observation({"customer_1": "burger"})
    assert eng.poll_advice(obs, serve()) is None


def test_traces_stay_bounded_across_many_rejections():
    """Failure paths must not grow the trace list without bound."""
    eng = engine_with("not-a-candidate")
    obs = observation({"customer_1": "burger", "customer_2": "burger"}, frame_index=1)
    for _ in range(60):
        eng.request_advice(obs, serve("burger", "customer_1"))
        answer_arrives(eng)
        eng.poll_advice(obs, serve("burger", "customer_1"))
    assert len(eng.traces) <= 100, f"traces grew to {len(eng.traces)}"
