"""Regression tests for the 2026-11-23 live round forensics.

Each test encodes a defect measured on
``logs/rounds/play_round_events-20261123-182401-73173.jsonl`` and the frames
saved in ``logs/capture/navigator/20261123-182403/``. Evidence and reasoning
live in ``docs/performance/post-gameplay-forensics.md``.

These are synthetic reproductions of the *observed state transitions*, never a
replay of real gameplay pixels: the round was captured as a decision log plus
four screenshots, so nothing here claims to reconstruct the video.
"""

from __future__ import annotations

from pathlib import Path

from core.config import load_config
from core.cooking_scheduler import Planner, WorldState
from core.order_detector import GameObservation, OrderItem, OrderSlot, StationSlot
from core.recipe_engine import Recipe, RecipeBook, Step
from core.state_machine import CookingAgent
from core.types import Box, Point


# --------------------------------------------------------------------------- helpers
def station(sid: str, state: str = "idle", conf: float = 0.9,
            product: str | None = None) -> StationSlot:
    return StationSlot(id=sid, open_point=Point(10, 10), box=Box(0, 0, 40, 40),
                       state=state, progress=0.0, progress_confidence=0.9,
                       product=product, confidence=conf)


def customer(cid: str, items: list[tuple[str, int]] | None = None,
             deadline: float | None = None) -> OrderSlot:
    pairs = [("fries", 1)] if items is None else items
    return OrderSlot(id=cid, order_box=Box(0, 0, 100, 200), tap_point=Point(50, 100),
                     items=[OrderItem(food=f, quantity=q) for f, q in pairs],
                     confidence=0.95, order_confidence=0.95, deadline_fill=deadline,
                     deadline_confidence=0.9 if deadline is not None else 0.0)


def recipe(name: str, stations: tuple[str, ...] = ("fryer_fries",), validated: bool = True,
           duration: float = 0.0) -> Recipe:
    steps = [Step("assign_station", {"station": s}) for s in stations]
    steps += [Step("assemble", {"item": name}), Step("serve", {"customer": "any"})]
    return Recipe(name=name, steps=steps, validated=validated, duration_hint=duration)


def book(*recipes: Recipe) -> RecipeBook:
    rb = RecipeBook(None)
    rb.recipes = {r.name: r for r in recipes}
    return rb


def obs(customers=None, stations=None, ready=None) -> GameObservation:
    return GameObservation(customers=list(customers or []),
                           stations=list(stations or []),
                           ready_items=list(ready or []))


class _FakeClock:
    """Monotonic clock the test drives by hand."""

    def __init__(self, start: float = 1000.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def agent_with_round(default_round_seconds, session_seconds: float = 600.0):
    """A CookingAgent wired only for clock arithmetic (no capture, no gestures)."""
    agent = CookingAgent(None, None, None, None,
                         {"round_seconds_default": default_round_seconds,
                          "session_seconds": session_seconds},
                         clock=_FakeClock())
    agent.start()
    return agent


# --------------------------------------- defect 1: a guessed clock expiring is not evidence
class TestExpiredGuessedClockIsNotEvidence:
    """The round ran 141 s; ``round_seconds_default: 90`` was treated as measured truth.

    Measured consequence in the live log: the last ``START_COOKING`` is at
    t=90.44 s — exactly where the 90 s model expires — and all 85 actions after
    it are serves of stock already sitting on the counter. Five stations
    (``soda``, ``icecream``, ``plateprep``, ``oven``, ``fryer_fries``) were left
    mid-job at round end, which is exactly the ``pending_jobs`` block in
    ``round_summary``.

    A config number is a guess. Once it is spent it must degrade to "unknown"
    rather than assert "the round is over", because the scheduler reads zero as
    authoritative and stops cooking for the rest of the round.
    """

    def test_a_spent_guessed_round_clock_reports_unknown_not_zero(self):
        agent = agent_with_round(default_round_seconds=90.0)
        agent.clock.advance(91.0)
        assert agent.round_remaining() is None, (
            "an exhausted *guessed* round length must report unknown, not 0.0: "
            "the scheduler treats 0.0 as measured truth and stops cooking"
        )

    def test_a_spent_guessed_round_clock_still_lets_the_scheduler_cook(self):
        planner = Planner(book(recipe("fries", duration=1.7)),
                          {"proactive_prep": True, "opening_prep": True},
                          require_validated=True)
        observation = obs([customer("customer_slot_0", [("fries", 1)])],
                          [station("fryer_fries")])
        agent = agent_with_round(default_round_seconds=90.0)
        agent.clock.advance(91.0)
        action = planner.plan(observation, WorldState(), now=100.0,
                              session_remaining=agent.round_remaining())
        assert action.type == "START_COOKING", (
            "an expired round estimate must not suppress cooking "
            f"(got {action.type}/{action.reason})"
        )

    def test_a_guessed_round_clock_reports_remaining_time_before_it_expires(self):
        """The estimate stays useful while it still has time left on it."""
        agent = agent_with_round(default_round_seconds=120.0)
        agent.clock.advance(20.0)
        remaining = agent.round_remaining()
        assert remaining is not None and 99.0 <= remaining <= 100.5


# ------------------------------- defect 2: a measured round length must still hard-stop
class TestMeasuredRoundLengthStillHardStops:
    """Degrading a *guess* to unknown must not weaken a measured clock.

    ``round_seconds`` read from the shop UI is a verified reading, so when it is
    spent the round really is over and the scheduler must see 0.0.
    """

    def test_a_verified_round_length_reports_zero_once_spent(self):
        class _Usable:
            value = 120.0

            @staticmethod
            def usable(*_a, **_k) -> bool:
                return True

        class _Shop:
            round_seconds = _Usable()

        agent = agent_with_round(default_round_seconds=90.0)
        agent.shop_state = _Shop()
        agent.clock.advance(121.0)
        assert agent.round_remaining() == 0.0


# --------------------------------------- defect 3: the guard against slow dishes must hold
def test_a_genuinely_short_round_still_refuses_a_dish_that_cannot_finish():
    """The 'can it finish in time' guard must keep working on real remaining time."""
    planner = Planner(book(recipe("fries", duration=1.7)), {"proactive_prep": True},
                      require_validated=True)
    observation = obs([customer("customer_slot_0", [("fries", 1)])],
                      [station("fryer_fries")])
    # 1.0 s left, dish needs 1.7 s * 0.9 = 1.53 s -> cannot finish.
    assert planner.plan(observation, WorldState(), now=1.0,
                        session_remaining=1.0).type != "START_COOKING"


# ------------------------------- defect 4: the configured round length was simply wrong
def test_configured_round_length_matches_the_verified_countdown():
    """``round_seconds_default: 90`` was falsified by the live round.

    The first gameplay frame (``002_gameplay_confirmed_TAP_MULAI.png``) shows
    **120** in the top-centre banner, and the round-end overlay only arrived at
    ~141 s wall clock with serves still landing at t=134 s. A wrong constant here
    is a fabricated game rule, so the default is corrected to the measured value.
    """
    cfg_path = Path(__file__).resolve().parents[1] / "config.yaml"
    default = load_config(cfg_path).section("runtime").get("round_seconds_default")
    assert default == 120, (
        "round_seconds_default must equal the countdown measured on "
        f"002_gameplay_confirmed_TAP_MULAI.png (120 s), got {default!r}"
    )


# ---------------------------------- defect: an idle tick must not be labelled "dedupe"
def test_an_idle_tick_is_reported_as_no_action_not_as_a_dedupe():
    """The plan's fallthrough WAIT was labelled ``dedupe``.

    In the live round that produced 59 consecutive ``WAIT/dedupe`` records over
    14.71 s, which reads as a duplicate-suppression bug while actually meaning
    "nothing was available to do". A reason string is the only diagnostic an
    operator gets from the action log, so it has to name the real cause.
    """
    planner = Planner(book(recipe("fries")), {"proactive_prep": False},
                      require_validated=True)
    # No customer, no station, no ready item: nothing is actionable this tick.
    action = planner.plan(obs(), WorldState(), now=1.0, session_remaining=60.0)
    assert action.type == "WAIT"
    assert action.reason == "no_action", (
        f"an idle tick must say so, got reason={action.reason!r}"
    )
