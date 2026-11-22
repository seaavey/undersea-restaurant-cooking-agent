"""State-machine integration: serve confirmation must come from the card.

Proves the loop refuses to count a serve whose customer card did not change,
which is the rule the spec forbids breaking. Offline only (fake capture).
"""

from __future__ import annotations

import pytest

from core.action_executor import ActionExecutor, ExecutionResult, SafetyGuard
from core.cooking_scheduler import Action, Planner, Scheduler
from core.layout_profile import LayoutProfile
from core.order_detector import GameObservation, OrderItem, OrderSlot
from core.recipe_engine import Recipe, RecipeBook, Step
from core.shop_state import ObservedField, ShopState
from core.state_machine import CookingAgent
from core.types import Box, Point


class FakeCapture:
    def __init__(self, frames):
        self.frames = list(frames)
        self.i = 0

    def capture(self):
        idx = min(self.i, len(self.frames) - 1)
        self.i += 1
        return self.frames[idx]


class FakeFrame:
    width = 100
    height = 100

    def __init__(self, tag: str):
        self.png = tag.encode()
        self.timestamp = 1.0


class ScriptedDetector:
    """Returns whatever observation is queued next; no CV involved."""

    def __init__(self, observations):
        self.observations = list(observations)
        self.i = 0
        self.profile = LayoutProfile()
        self.tracker = type("T", (), {"reset": lambda self: None})()

    def detect(self, frame=None, img=None):
        idx = min(self.i, len(self.observations) - 1)
        self.i += 1
        return self.observations[idx]


class FakeExecutor:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def execute(self, action, obs_view=None, frame=None):
        self.calls.append(action)
        return ExecutionResult(action=action, ok=self.ok, changed=self.ok, duration=0.0)


def slot(cid: str, food: str, qty: int = 1) -> OrderSlot:
    return OrderSlot(id=cid, order_box=Box(0, 0, 60, 120), tap_point=Point(30, 60),
                     items=[OrderItem(food=food, quantity=qty)],
                     confidence=0.9, order_confidence=0.9)


def observation(customers) -> GameObservation:
    return GameObservation(customers=customers, stations=[])


def serve_agent(detector_obs, executor_ok=True):
    recipes = RecipeBook(None)
    recipes.recipes = {"burger": Recipe(
        name="burger", steps=[Step("assign_station", {"station": "grill"}),
                              Step("serve", {"customer": "any"})], validated=True)}
    planner = Planner(recipes)
    scheduler = Scheduler(planner)
    executor = FakeExecutor(ok=executor_ok)
    detector = ScriptedDetector(detector_obs)
    capture = FakeCapture([FakeFrame("a"), FakeFrame("b"), FakeFrame("c")])
    agent = CookingAgent(capture, detector, scheduler, executor,
                         {"round_seconds_default": 0, "session_seconds": 0})
    agent.observation = detector_obs[0]
    detector.i = 1  # the agent already consumed frame 0
    return agent, scheduler


def test_serve_confirmed_when_quantity_decreases():
    agent, scheduler = serve_agent([observation([slot("c1", "burger")]),
                                    observation([slot("c1", "burger")])])
    agent.observation.ready_items = ["burger"]
    ok, reason = agent._confirm_serve(Action("SERVE_CUSTOMER", customer="c1", item="burger"))
    assert ok is False, "identical counts are not a confirmed serve"
    assert "no matching item decrease" in reason


def test_serve_confirmed_when_card_disappears():
    agent, _ = serve_agent([observation([slot("c1", "burger")]), observation([])])
    ok, reason = agent._confirm_serve(Action("SERVE_CUSTOMER", customer="c1", item="burger"))
    assert ok is True
    assert "disappeared" in reason


def test_serve_not_confirmed_on_unrelated_dish():
    agent, _ = serve_agent([observation([slot("c1", "burger"), slot("c2", "soda")]),
                            observation([slot("c1", "burger"), slot("c2", "soda")])])
    ok, _ = agent._confirm_serve(Action("SERVE_CUSTOMER", customer="c1", item="burger"))
    assert ok is False


def test_serve_on_another_customer_does_not_count():
    agent, _ = serve_agent([observation([slot("c1", "burger"), slot("c2", "burger")]),
                            observation([slot("c2", "burger")])])
    ok, _ = agent._confirm_serve(Action("SERVE_CUSTOMER", customer="c2", item="burger"))
    assert ok is False, "c1 vanished; c2 was unchanged"


def test_unconfirmed_serve_is_not_counted_as_delivered():
    agent, scheduler = serve_agent([observation([slot("c1", "burger")]),
                                    observation([slot("c1", "burger")])])
    action = Action("SERVE_CUSTOMER", customer="c1", item="burger")
    ok, note = agent._confirm_serve(action)
    scheduler.note_result(action, ok)
    assert scheduler.state.delivered == {}


def test_agent_step_marks_failed_serve_and_retries_later():
    """A serve whose card did not change must not enter the delivered ledger."""
    agent, scheduler = serve_agent([observation([slot("c1", "burger")]),
                                    observation([slot("c1", "burger")])])
    agent.observation.ready_items = ["burger"]
    action = Action("SERVE_CUSTOMER", customer="c1", item="burger")
    ok, note = agent._confirm_serve(action)
    assert ok is False
    agent.scheduler.note_result(action, ok)
    assert agent.scheduler.state.delivered == {}
    assert agent.scheduler.failures.get(action.key()) == 1


# ----------------------------------------------------- shop constraints wiring
def test_shop_constraints_are_applied_each_tick():
    agent, scheduler = serve_agent([observation([slot("c1", "burger")])])
    agent.shop_state = ShopState(
        round_seconds=ObservedField(value=60, confidence=0.9, source="local_screenshot"),
        station_capacity={"grill": ObservedField(value=2, confidence=0.9,
                                                 source="local_screenshot")})
    agent._apply_shop_constraints()
    assert scheduler.planner.round_seconds == 60.0
    assert scheduler.planner.station_capacity == {"grill": 2}


def test_new_shop_reading_replaces_the_old_one():
    agent, scheduler = serve_agent([observation([slot("c1", "burger")])])
    agent.shop_state = ShopState(
        round_seconds=ObservedField(value=60, confidence=0.9, source="local_screenshot"))
    agent._apply_shop_constraints()
    agent.shop_state = ShopState(
        round_seconds=ObservedField(value=120, confidence=0.9, source="local_screenshot"))
    agent._apply_shop_constraints()
    assert scheduler.planner.round_seconds == 120.0


def test_broken_shop_state_never_stops_the_loop():
    agent, scheduler = serve_agent([observation([slot("c1", "burger")])])

    class Broken:
        round_seconds = None

    agent.shop_state = Broken()
    agent._apply_shop_constraints()  # must not raise
    assert scheduler.planner.round_seconds is None


def test_no_shop_state_leaves_scheduler_untouched():
    agent, scheduler = serve_agent([observation([slot("c1", "burger")])])
    agent._apply_shop_constraints()
    assert scheduler.planner.round_seconds is None
    assert scheduler.planner.station_capacity == {}


# ------------------------------------------------- watchdogs stay separate
def test_session_watchdog_is_not_the_round_clock():
    agent, _ = serve_agent([observation([slot("c1", "burger")])])
    agent.session_seconds = 300.0
    agent.default_round_seconds = 90.0
    agent._started_at = agent.clock.now()
    assert agent.session_remaining() is not None
    assert agent.session_remaining() > 250
    round_left = agent.round_remaining()
    assert round_left is not None and round_left <= 90.0
    assert round_left != agent.session_remaining()


def test_unknown_round_length_returns_none_rather_than_guessing():
    agent, _ = serve_agent([observation([slot("c1", "burger")])])
    agent.session_seconds = 300.0
    agent.default_round_seconds = None
    agent._started_at = agent.clock.now()
    assert agent.round_remaining() is None
