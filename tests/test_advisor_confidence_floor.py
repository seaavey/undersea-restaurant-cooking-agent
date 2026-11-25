"""The advisor must not override the scheduler at arbitrary low confidence.

`JevConfig.confidence_floor` (default 0.6) was parsed out of `config.yaml` and then
**never read anywhere in the codebase** — `rg confidence_floor core/` returned only
the field declaration and its default. So any answer the model produced could replace
the deterministic choice regardless of how sure it said it was.

That is not hypothetical. Of the 22 advisor answers recorded in the saved rounds, four
were genuine overrides of the scheduler's first pick, and one of those carried
`confidence: 0.0245` — the model reporting it was ~2 % sure, adopted anyway. The
scheduler's own reasoning is stronger evidence than that.

The floor is scoped to *reported* confidence. A response with `confidence: None` is not
rejected here, because the existing contract treats a missing field as legitimate and
seven tests encode that; changing it would be an unmeasured behaviour change. That
remaining gap is recorded rather than papered over.
"""

from __future__ import annotations

import pytest

from core.cooking_scheduler import Action
from core.decision_engine import DecisionEngine
from core.jev_client import JevClient, JevConfig
from core.order_detector import GameObservation, OrderItem, OrderSlot
from core.types import Box, Point


def observation() -> GameObservation:
    customers = [
        OrderSlot(f"customer_{i}", Box(0, 0, 10, 10), Point(5, 5),
                  [OrderItem("burger")], 0.9, 0.9)
        for i in (1, 2)
    ]
    return GameObservation(customers=customers, stations=[], ready_items=[])


def deterministic() -> Action:
    return Action("SERVE_CUSTOMER", customer="customer_1", item="burger")


def engine(choice: str, confidence, floor: float = 0.6, delay: float = 0.0) -> DecisionEngine:
    import json
    import time

    def transport(url, payload, headers, timeout):
        if delay:
            time.sleep(delay)
        body: dict = {"choice": choice, "reason": "test"}
        if confidence is not None:
            body["confidence"] = confidence
        return json.dumps({"choices": [{"message": {"content": json.dumps(body)}}]})

    client = JevClient(
        JevConfig(enabled=True, min_seconds_between_requests=0, confidence_floor=floor,
                  providers={"opencode": {"base_url": "fake", "model": "fake"}}),
        transport=transport,
    )
    return DecisionEngine(client=client, config={})


def wait_for_answer(eng: DecisionEngine, timeout: float = 5.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = eng._pending
        if pending is not None and pending.future.done():
            return
        time.sleep(0.005)
    raise AssertionError("advisor call never completed")


# ------------------------------------------------------- blocking arbitration
def test_a_low_confidence_override_falls_back_in_the_blocking_path():
    """The measured 0.0245 case: it must not replace the scheduler's choice."""
    eng = engine("customer_2", confidence=0.0245)
    action = eng.arbitrate(observation(), deterministic())
    assert action.customer == "customer_1", "the deterministic choice must survive"
    assert eng.last_source == "fallback"
    assert "below floor" in eng.last_trace.fallback_reason


def test_confidence_exactly_at_the_floor_is_admitted():
    """The floor is a minimum, not an exclusive bound."""
    action = engine("customer_2", confidence=0.6).arbitrate(observation(), deterministic())
    assert action.customer == "customer_2"


def test_just_below_the_floor_is_rejected():
    action = engine("customer_2", confidence=0.5999).arbitrate(observation(), deterministic())
    assert action.customer == "customer_1"


def test_a_confident_override_is_still_adopted():
    action = engine("customer_2", confidence=0.95).arbitrate(observation(), deterministic())
    assert action.customer == "customer_2"


def test_a_floor_of_zero_disables_the_check():
    """Configuring 0 is an explicit opt-out, so an old behaviour stays reachable."""
    action = engine("customer_2", confidence=0.01, floor=0.0).arbitrate(
        observation(), deterministic())
    assert action.customer == "customer_2"


def test_a_reported_missing_confidence_is_not_rejected():
    """Documented gap: absence of a confidence is not evidence of a low one."""
    eng = engine("customer_2", confidence=None)
    action = eng.arbitrate(observation(), deterministic())
    assert action.customer == "customer_2", (
        "a provider that omits confidence bypasses the floor; this is the known gap "
        "recorded in the report, not a silent pass"
    )


# ----------------------------------------------------- non-blocking admission
def test_a_low_confidence_override_is_rejected_out_of_band():
    eng = engine("customer_2", confidence=0.0245, delay=0.05)
    obs = observation()
    assert eng.request_advice(obs, deterministic()) is True
    wait_for_answer(eng)
    assert eng.poll_advice(obs, deterministic()) is None
    assert "below floor" in eng.last_trace.fallback_reason
    assert eng.advice_adopted == 0


def test_a_confident_override_is_adopted_out_of_band():
    eng = engine("customer_2", confidence=0.95, delay=0.05)
    obs = observation()
    assert eng.request_advice(obs, deterministic()) is True
    wait_for_answer(eng)
    action = eng.poll_advice(obs, deterministic())
    assert action is not None and action.customer == "customer_2"


def test_the_floor_is_checked_before_the_candidate_revalidation():
    """Order matters for the diagnostic: a low-confidence answer is not 'stale'."""
    eng = engine("customer_2", confidence=0.0245, delay=0.05)
    obs = observation()
    assert eng.request_advice(obs, deterministic()) is True
    wait_for_answer(eng)
    eng.poll_advice(obs, deterministic())
    assert eng.advice_rejected_stale == 0, (
        "a low-confidence answer is not a stale answer; conflating them would send "
        "the operator chasing freshness when the problem is model certainty"
    )


def test_the_real_measured_confidences_split_at_the_floor():
    """Replay the 22 recorded confidences and see what the floor now blocks.

    Recorded on the saved rounds (blocking-era answers, 2026-11-23/24). Three answers
    fall below 0.6, and two of those were among the four answers that actually
    overrode the scheduler — including the 0.0245 one. So the floor is not theoretical
    here: it would have prevented half of the real overrides from taking effect.
    """
    recorded = [0.9425, 0.9341, 0.9532, 0.994, 0.5649, 0.0245, 0.8094, 0.9395,
                0.7814, 0.6877, 0.7667, 0.7741, 0.7594, 0.8541, 0.9773, 0.9861,
                0.8246, 0.9527, 0.9751, 0.8096, 0.9599, 0.4665]
    overrides = [0.0245, 0.7667, 0.9599, 0.4665]     # the four that changed the pick
    assert len(recorded) == 22 and len(overrides) == 4

    blocked = [c for c in recorded if c < 0.6]
    assert blocked == [0.5649, 0.0245, 0.4665], f"expected three, got {blocked}"

    blocked_overrides = [c for c in overrides if c < 0.6]
    assert blocked_overrides == [0.0245, 0.4665], (
        "half the real overrides were below the floor; got "
        f"{blocked_overrides}"
    )
