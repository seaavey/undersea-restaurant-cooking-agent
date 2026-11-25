"""The tick path must not block on the AI advisor.

`StateMachine._decide` used to call `DecisionEngine.arbitrate`, which performs a
synchronous HTTP request with an 8 s configured timeout. A live round measured
22 such calls at p50 1.467 s / max 1.719 s — roughly 28 s of a ~120 s round with
no frame captured.

These tests drive the real `CookingAgent.step()` with an advisor whose transport
never returns until the test releases it, and assert the tick still finishes.
"""

from __future__ import annotations

import threading
import time

import pytest

from core.action_executor import ExecutionResult
from core.cooking_scheduler import Action, Planner, Scheduler
from core.decision_engine import DecisionEngine
from core.jev_client import JevClient, JevConfig
from core.order_detector import GameObservation, OrderItem, OrderSlot
from core.recipe_engine import RecipeBook
from core.state_machine import CookingAgent, State
from core.types import Box, Point


class Frame:
    width = 100
    height = 100

    def __init__(self):
        self.png = b"frame"
        self.timestamp = 1.0
        self.meta = {}


class Capture:
    def __init__(self):
        self.calls = 0

    def capture(self):
        self.calls += 1
        return Frame()


class Detector:
    """Two customers wanting the same dish -> a genuinely ambiguous serve target.

    `deadline_confidence=0.0` keeps the ambiguity alive: the scheduler's own
    "deadlines are clear, skip the advisor" rule needs `>= 0.5`, so this is the
    case where the advisor really is consulted.
    """

    def __init__(self):
        self.calls = 0
        self.tracker = type("T", (), {"reset": lambda self: None})()
        self._frame = 0

    def detect(self, frame=None, img=None):
        self.calls += 1
        self._frame += 1
        return GameObservation(
            frame_index=self._frame,
            customers=[
                OrderSlot(id=f"customer_{i}", order_box=Box(0, 0, 60, 120),
                          tap_point=Point(30 * i, 60),
                          items=[OrderItem(food="burger", quantity=1)],
                          confidence=0.9, order_confidence=0.9,
                          deadline_fill=0.5, deadline_confidence=0.0)
                for i in (1, 2)
            ],
            stations=[],
        )


class Executor:
    def __init__(self):
        self.calls = []

    def execute(self, action, obs_view=None, frame=None):
        self.calls.append(action)
        return ExecutionResult(action=action, ok=True, changed=True, duration=0.0)


class ScriptedScheduler(Scheduler):
    """Always returns the same ambiguous serve, so every tick is advisor-eligible.

    The real scheduler answers WAIT once a dedupe window swallows a repeated
    serve, and `DecisionEngine._ambiguity_of` returns None for WAIT — which
    would silently make the tick block-free for the wrong reason.
    """

    def decide(self, obs, deadline_hint=None, session_remaining=None):  # noqa: D102
        return Action("SERVE_CUSTOMER", customer="customer_1", item="burger",
                      reason="serve_ready", priority=2)


def _gated_client(gate: threading.Event) -> tuple[JevClient, list]:
    calls: list = []

    def transport(url, payload, headers, timeout):
        calls.append(payload)
        gate.wait(timeout=10.0)  # a network call that is *not* answering yet
        return '{"choices": [{"message": {"content": "{\\"choice\\": \\"customer_2\\"}"}}]}'

    client = JevClient(
        JevConfig(enabled=True, min_seconds_between_requests=0.0, max_requests_per_minute=1000,
                  providers={"opencode": {"base_url": "fake", "model": "fake"}}),
        transport=transport,
    )
    return client, calls


def _agent(decision_engine, config_extra=None, scheduler=None):
    cfg = {"round_seconds_default": 0, "session_seconds": 0, "dry_run": True,
           "tick_seconds": 0.0}
    cfg.update(config_extra or {})
    scheduler = scheduler or ScriptedScheduler(Planner(RecipeBook(None)))
    return CookingAgent(Capture(), Detector(), scheduler, Executor(), cfg,
                        decision_engine=decision_engine)


def test_tick_does_not_wait_for_the_advisor_transport():
    """The round's most expensive stall: 1.47 s of wall clock per ambiguous tick."""
    gate = threading.Event()
    client, calls = _gated_client(gate)
    engine = DecisionEngine(client)
    agent = _agent(engine)
    try:
        started = time.monotonic()
        result = agent.step()
        elapsed = time.monotonic() - started
        # Generous versus the measured 1.467 s p50: any real block fails here.
        assert elapsed < 1.0, f"a tick spent {elapsed:.3f}s waiting on the advisor"
        assert len(calls) <= 1, f"more than one request in flight: {len(calls)}"
        assert result.state in {State.OBSERVE, State.DECIDE, State.ACT, State.VERIFY}
    finally:
        gate.set()
        engine.shutdown(wait=True)


def test_a_late_answer_is_still_revalidated_against_current_state():
    """Adoption across frames is intended; adoption of a vanished customer is not.

    Earlier this test asserted "a later frame must never adopt" — which the
    measured 0 % adoption rate proved wrong, since one tick is shorter than one
    advisor call. What must still hold: the answer is re-validated against the
    observation being decided NOW, so a customer who left invalidates it.
    """
    gate = threading.Event()
    client, _ = _gated_client(gate)
    engine = DecisionEngine(client)
    agent = _agent(engine)
    try:
        agent.step()          # dispatches advice about frame 1
        gate.set()            # answer arrives after the loop moved on
        for _ in range(200):
            if engine._pending is None or engine._pending.future.done():
                break
            time.sleep(0.005)
        assert engine._pending is not None and engine._pending.future.done()
        agent.step()          # now deciding frame 2, same two customers
        assert engine.advice_adopted == 1, "a still-valid answer should be usable"

        # Now make the framework prove the re-validation half: ask again, then
        # decide against an observation where the answered customer is gone.
        gate.clear()
        assert agent.observation is not None
        assert engine.request_advice(agent.observation,
                                     Action("SERVE_CUSTOMER", customer="customer_1",
                                            item="burger", reason="serve_ready", priority=2))
        gate.set()
        for _ in range(200):
            if engine._pending is None or engine._pending.future.done():
                break
            time.sleep(0.005)
        assert agent.observation is not None
        narrowed = GameObservation(
            frame_index=agent.observation.frame_index + 1,
            customers=[OrderSlot(id="customer_1", order_box=Box(0, 0, 60, 120),
                                 tap_point=Point(30, 60),
                                 items=[OrderItem(food="burger", quantity=1)],
                                 confidence=0.9, order_confidence=0.9)],
            stations=[],
        )
        assert engine.poll_advice(narrowed, Action("SERVE_CUSTOMER", customer="customer_1",
                                                   item="burger",
                                                   reason="serve_ready", priority=2)) is None
        assert engine.advice_rejected_unoffered >= 1
    finally:
        gate.set()
        engine.shutdown(wait=True)


def test_blocking_mode_is_still_available_for_callers_that_want_it():
    """Opting out must restore the previous semantics, not silently no-op."""
    gate = threading.Event()
    client, calls = _gated_client(gate)
    engine = DecisionEngine(client)
    agent = _agent(engine, {"nonblocking_advisor": False})
    gate.set()  # let the transport answer immediately
    try:
        agent.step()
        assert calls, "blocking mode must actually call the advisor"
        # Blocking mode resolves inside _decide, so an answer is used the same tick.
        assert engine.advice_adopted == 0, "blocking mode must not use the async path"
        assert engine.last_source == "jev"
    finally:
        gate.set()
        engine.shutdown(wait=True)
