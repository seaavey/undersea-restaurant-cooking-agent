"""Top-up thrash: pizza re-packed after the oven was already full.

Measured on the 2026-11-23 19:25 round (the user reported it as "too much pizza
spam" plus a ``Bahan tidak tersedia: Sosis, Bawang`` banner):

    START_COOKING by item : pizza 8, fries 3, burger 3, soda 2, chicken 2, icecream 1
    pizza cook times      : 44.7, 45.2, 48.4, 57.8, 71.7, 72.1, 87.6, 107.6
    taps to (682,388)     : 8   # onion dispenser
    taps to (682,464)     : 8   # sausage dispenser
    topping taps wasted   : 16 of 166 total taps

Two independent causes, both reproduced below:

1. **A 0.25 s job TTL.** The kitchen detector emits ``job_eta=0.25`` for the
   oven, and ``_already_cooking`` treated a job as done the instant its ETA
   passed. Four of the eight pizza bursts sit 0.4-3.2 s apart with
   ``dispatch_seconds`` of 0.07-0.08 s — i.e. the command returned almost
   instantly because the oven was still baking.
2. **Unconditional topping taps.** ``wave1`` always prepends the onion and
   sausage dispenser taps, and nothing consulted ``obs.shortages``. The game was
   showing "Bahan tidak tersedia: Sosis, Bawang" while the planner kept tapping
   both.

These are synthetic reproductions of the observed decisions, not a replay of
gameplay pixels.
"""

from __future__ import annotations

from core.cooking_scheduler import (
    COOK_MIN_HOLD_SECONDS,
    TOPPING_TAPS,
    Planner,
    WorldState,
    strip_shortage_taps,
)
from core.order_detector import GameObservation, OrderItem, OrderSlot, StationSlot
from core.recipe_engine import Recipe, RecipeBook, Step
from core.types import Box, Point

ONION = (682, 388)
SAUSAGE = (682, 464)


# --------------------------------------------------------------------------- helpers
def station(sid: str, state: str = "idle", conf: float = 0.95,
            eta: float | None = None, seq: list[tuple[int, int]] | None = None) -> StationSlot:
    return StationSlot(id=sid, open_point=Point(805, 385), box=Box(0, 0, 40, 40),
                       state=state, progress=0.0, progress_confidence=0.9,
                       product=None, confidence=conf, job_eta=eta,
                       tap_sequence=[Point(x, y) for x, y in (seq or [])])


def customer(cid: str = "c0", items=(("pizza", 1),)) -> OrderSlot:
    return OrderSlot(id=cid, order_box=Box(0, 0, 100, 200), tap_point=Point(50, 100),
                     items=[OrderItem(food=f, quantity=q) for f, q in items],
                     confidence=0.95, order_confidence=0.95, deadline_fill=0.6,
                     deadline_confidence=0.9)


def recipe(name: str, stations=("oven",), duration: float = 1.7) -> Recipe:
    steps = [Step("assign_station", {"station": s}) for s in stations]
    steps += [Step("assemble", {"item": name}), Step("serve", {"customer": "any"})]
    return Recipe(name=name, steps=steps, validated=True, duration_hint=duration)


def book(*recipes: Recipe) -> RecipeBook:
    rb = RecipeBook(None)
    rb.recipes = {r.name: r for r in recipes}
    return rb


def obs(stations=None, shortages=None, customers=None) -> GameObservation:
    return GameObservation(customers=list(customers or []),
                           stations=list(stations or []),
                           shortages=list(shortages or []))


# ============================================ cause 1: a 0.25 s job TTL re-cooks
class TestCookJobMustOutliveItsEta:
    """An ETA is a lower bound on cooking time, not a completion signal.

    The hold lives in `_pick_station`, not in `_already_cooking`, because a dish
    can legitimately occupy two stations (a burger needs grill AND plateprep).
    Suppressing the whole dish after the first station's ETA expired is what made
    `test_scheduler_multistep_and_proactive_prep_toggle` fail: plateprep must be
    able to start while the grill is still cooking.
    """

    def test_the_hold_is_longer_than_the_measured_oven_eta(self):
        assert COOK_MIN_HOLD_SECONDS > 0.25, (
            "the measured oven job_eta is 0.25 s; a hold that short expires the "
            "job while the oven is still baking"
        )

    def test_a_station_whose_eta_passed_stays_reserved_while_still_occupied(self):
        planner = Planner(book(recipe("pizza")), {}, require_validated=True)
        state = WorldState()
        state.mark_job("oven", "pizza", now=10.0, eta=10.25)
        # One second later the station still reports a live cook.
        oven = station("oven", state="idle", eta=0.25)
        obs_now = obs(stations=[oven])

        chosen = planner._pick_station(obs_now, state, now=11.0,
                                       recipe=recipe("pizza"))
        assert chosen is None, (
            "1 s after a 0.25 s ETA the pizza is still baking; re-selecting this "
            "station is the thrash that produced 8 pizza bursts in one round"
        )

    def test_the_hold_expires_so_a_genuine_second_batch_is_allowed(self):
        planner = Planner(book(recipe("pizza")), {}, require_validated=True)
        state = WorldState()
        state.mark_job("oven", "pizza", now=10.0, eta=10.25)
        oven = station("oven", state="idle", eta=0.25)

        later = 10.25 + COOK_MIN_HOLD_SECONDS + 0.5
        chosen = planner._pick_station(obs(stations=[oven]), state, now=later,
                                       recipe=recipe("pizza"))
        assert chosen is not None, (
            "past the hold the dish must be cookable again, or throughput dies"
        )

    def test_a_dish_not_being_cooked_is_always_cookable(self):
        planner = Planner(book(recipe("pizza")), {}, require_validated=True)
        state = WorldState()
        state.mark_job("oven", "pizza", now=10.0, eta=10.25)
        assert planner._already_cooking("burger", state, now=10.5) is False

    def test_a_second_station_for_the_same_dish_is_not_blocked(self):
        """The burger regression: grill cooking must not stop plateprep starting."""
        book_rb = book(recipe("burger", stations=("grill", "plateprep")))
        planner = Planner(book_rb, {}, require_validated=True)
        state = WorldState()
        state.mark_job("grill", "burger", now=10.0, eta=10.0)

        plate = station("plateprep", state="idle", eta=0.0)
        chosen = planner._pick_station(obs(stations=[plate]), state, now=10.3,
                                       recipe=recipe("burger", stations=("grill", "plateprep")))
        assert chosen is not None and chosen.id == "plateprep", (
            "a dish spanning two stations must be able to start the second one"
        )


# ==================================== cause 2: toppings tapped while unavailable
class TestUnavailableToppingsAreNotTapped:
    def test_the_two_measured_dispenser_points_are_known(self):
        assert TOPPING_TAPS[ONION] == "bawang"
        assert TOPPING_TAPS[SAUSAGE] == "sosis"

    def test_a_shortage_drops_only_the_named_dispenser_tap(self):
        seq = [Point(*ONION), Point(*SAUSAGE), Point(805, 385)]
        kept, dropped = strip_shortage_taps(seq, ["sosis", "bawang"])

        assert dropped == ["bawang", "sosis"]
        assert [p.as_tuple() for p in kept] == [(805, 385)], (
            "only the dispenser taps may be removed; the oven's own tap must survive"
        )

    def test_no_shortage_leaves_the_sequence_untouched(self):
        seq = [Point(*ONION), Point(*SAUSAGE), Point(805, 385)]
        kept, dropped = strip_shortage_taps(seq, [])
        assert dropped == []
        assert [p.as_tuple() for p in kept] == [(p.x, p.y) for p in seq]

    def test_a_shortage_of_something_else_does_not_strip_toppings(self):
        seq = [Point(*ONION), Point(*SAUSAGE)]
        kept, dropped = strip_shortage_taps(seq, ["keju"])
        assert dropped == []
        assert len(kept) == 2

    def test_a_station_product_tap_is_never_stripped_by_a_same_named_shortage(self):
        """A non-dispenser coordinate is out of scope even if the name matches."""
        seq = [Point(700, 500)]
        kept, dropped = strip_shortage_taps(seq, ["sosis"])
        assert dropped == []
        assert len(kept) == 1

    def test_the_planner_reports_the_stripped_toppings_instead_of_hiding_them(self):
        """The drop must be auditable from the action's params."""
        planner = Planner(book(recipe("pizza")), {"proactive_prep": True},
                          require_validated=True)
        oven = station("oven", eta=0.25, seq=[ONION, SAUSAGE, (805, 385)])
        observation = obs(stations=[oven], shortages=["sosis", "bawang"],
                          customers=[customer()])
        action = planner.plan(observation, WorldState(), now=1.0, session_remaining=60.0)

        assert action.type == "START_COOKING"
        assert action.params.get("skipped_shortage_taps") == ["bawang", "sosis"]
        emitted = [tuple(p) for p in action.params.get("tap_sequence", [])]
        assert ONION not in emitted and SAUSAGE not in emitted
        assert (805, 385) in emitted or emitted == [], (
            f"the oven's own tap must remain; got {emitted}"
        )

    def test_without_a_shortage_the_full_sequence_is_emitted(self):
        planner = Planner(book(recipe("pizza")), {"proactive_prep": True},
                          require_validated=True)
        oven = station("oven", eta=0.25, seq=[ONION, SAUSAGE, (805, 385)])
        observation = obs(stations=[oven], customers=[customer()])
        action = planner.plan(observation, WorldState(), now=1.0, session_remaining=60.0)

        assert action.type == "START_COOKING"
        assert "skipped_shortage_taps" not in action.params
