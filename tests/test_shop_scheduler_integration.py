"""Integration: verified shop state must reach the scheduler, and stale shop
state must never outrank a fresh gameplay observation.

These run fully offline against synthetic observations — they prove wiring and
decision logic, not live gameplay.
"""

from __future__ import annotations

import pytest

from core.cooking_scheduler import Planner, Scheduler, WorldState
from core.order_detector import GameObservation, OrderItem, OrderSlot, StationSlot
from core.recipe_engine import Recipe, RecipeBook, Step
from core.shop_state import (Buff, CookConstraints, ObservedField, ShopObservation,
                             ShopState, cook_constraints, merge_shop_state)
from core.types import Box, Point


def station(sid: str, state: str = "idle") -> StationSlot:
    return StationSlot(id=sid, open_point=Point(5, 5), box=Box(0, 0, 30, 30), state=state,
                       progress=0.0, progress_confidence=0.9, product=None, confidence=0.9)


def customer(cid: str, food: str = "burger") -> OrderSlot:
    return OrderSlot(id=cid, order_box=Box(0, 0, 80, 160), tap_point=Point(40, 80),
                     items=[OrderItem(food=food)], confidence=0.9, order_confidence=0.9)


def recipe(name: str, stations: tuple[str, ...], duration: float = 0.0) -> Recipe:
    steps = [Step("assign_station", {"station": s}) for s in stations]
    steps += [Step("assemble", {"item": name}), Step("serve", {"customer": "any"})]
    return Recipe(name=name, steps=steps, validated=True, duration_hint=duration)


def book(*recipes: Recipe) -> RecipeBook:
    rb = RecipeBook(None)
    rb.recipes = {r.name: r for r in recipes}
    return rb


def obs(customers, stations) -> GameObservation:
    return GameObservation(customers=list(customers), stations=list(stations))


def verified(**fields) -> ShopObservation:
    """A shop read whose values came from a local screenshot."""
    return ShopObservation(
        frame_id=1, timestamp=100.0, screen="shop", screen_confidence=0.9,
        fields={k: ObservedField(value=v, confidence=0.9, source="local_screenshot",
                                 observed_at=100.0) for k, v in fields.items()},
    )


# ------------------------------------------------- shop -> scheduler plumbing
def test_verified_round_length_reaches_the_planner():
    state = ShopState().apply(verified(round_seconds=60))
    planner = Planner(book(recipe("burger", ("grill",), duration=45.0)))
    planner.apply_constraints(cook_constraints(state))
    assert planner.round_seconds == 60.0
    # 45 s dish, 30 s round -> must not be started
    action = planner.plan(obs([customer("c1")], [station("grill")]), WorldState(),
                          now=0.0, session_remaining=30.0)
    assert action.type == "WAIT"


def test_verified_station_capacity_limits_parallel_jobs():
    state = ShopState().apply(verified(station_capacity_oven=1))
    planner = Planner(book(recipe("pizza", ("oven",))))
    planner.apply_constraints(cook_constraints(state))
    assert planner.station_capacity == {"oven": 1}
    world = WorldState()
    world.mark_job("oven_1", "pizza", 0.0)
    action = planner.plan(obs([customer("c1", "pizza")], [station("oven_1"), station("oven_2")]),
                          world, now=1.0)
    assert action.type == "WAIT", action


def test_unverified_shop_data_does_not_change_scheduling():
    """A guide-sourced value must be ignored exactly like no value at all."""
    guide = ShopObservation(fields={
        "round_seconds": ObservedField(value=60, confidence=0.99, source="guide"),
        "station_capacity_oven": ObservedField(value=3, confidence=0.99, source="guide"),
    })
    state = ShopState().apply(guide)
    constraints = cook_constraints(state)
    assert constraints.round_seconds is None
    assert constraints.station_capacity == {}
    planner = Planner(book(recipe("burger", ("grill",), duration=45.0)))
    planner.apply_constraints(constraints)
    action = planner.plan(obs([customer("c1")], [station("grill")]), WorldState(), now=0.0)
    # round length unknown -> the "will it fit" check is skipped, cooking proceeds
    assert action.type == "START_COOKING"


def test_locked_food_from_shop_blocks_scheduling():
    state = ShopState().apply(verified(unlocked_foods=["burger"]))
    planner = Planner(book(recipe("pizza", ("oven",))))
    planner.apply_constraints(cook_constraints(state))
    action = planner.plan(obs([customer("c1", "pizza")], [station("oven")]),
                          WorldState(), now=0.0)
    assert action.type == "WAIT"


# --------------------------------------------------- upgrade invalidates timing
def test_new_upgrade_replaces_the_stale_round_length():
    state = ShopState().apply(verified(round_seconds=60))
    assert cook_constraints(state).round_seconds == 60.0
    state = state.apply(verified(round_seconds=120))
    assert cook_constraints(state).round_seconds == 120.0


def test_expired_buff_is_not_reported_active():
    state = ShopState(buffs=[Buff(name="extra_time", effect="round_seconds", amount=10,
                                  observed_at=0.0, expires_at=50.0, confidence=0.9)])
    assert state.active_buffs(now=10.0)
    assert not state.active_buffs(now=60.0)


def test_lower_confidence_read_cannot_downgrade_verified_state():
    good = verified(round_seconds=90)
    weak = ShopObservation(fields={
        "round_seconds": ObservedField(value=60, confidence=0.55, source="local_screenshot")})
    state = ShopState().apply(good).apply(weak)
    assert cook_constraints(state).round_seconds == 90.0


# ------------------------------------------- observation outranks stale shop
def test_observed_customers_beyond_shop_capacity_is_flagged_not_obeyed():
    """Gameplay wins: we never drop a real customer because the shop said 1."""
    state = ShopState().apply(verified(max_customers=1))
    planner = Planner(book(recipe("burger", ("grill",))))
    planner.apply_constraints(cook_constraints(state))
    observation = obs([customer("c1"), customer("c2")], [station("grill")])
    action = planner.plan(observation, WorldState(), now=0.0)
    assert action.type == "START_COOKING", "a second observed customer must still be served"
    assert planner.capacity_mismatch == 1


# ------------------------------------------------- deterministic replay
def test_identical_inputs_produce_identical_decisions():
    def run() -> list[str]:
        planner = Planner(book(recipe("burger", ("grill",)), recipe("fries", ("fryer",))))
        scheduler = Scheduler(planner)
        observation = obs([customer("c1"), customer("c2", "fries")],
                          [station("grill"), station("fryer")])
        return [scheduler.decide(observation, {"c1": 500.0, "c2": 100.0}).key() for _ in range(3)]

    assert run() == run()


def test_unknown_visual_state_does_not_produce_a_cook_action():
    planner = Planner(book(recipe("burger", ("grill",))))
    observation = obs([customer("c1")], [station("grill", state="unknown")])
    assert planner.plan(observation, WorldState(), now=0.0).type == "WAIT"


# ------------------------------------------------- guarded purchase surface
def test_shop_module_exposes_no_executable_purchase_api():
    import core.shop_state as mod

    public = {name for name in dir(mod) if not name.startswith("_")}
    forbidden = {"buy", "purchase", "upgrade", "spend", "refresh"}
    assert not (public & forbidden)


def test_verified_empty_unlocked_foods_block_all_dishes():
    state = ShopState().apply(verified(unlocked_foods=[]))
    planner = Planner(book(recipe("pizza", ("oven",))))
    planner.apply_constraints(cook_constraints(state))
    assert planner.unlocked_foods == set()
    action = planner.plan(obs([customer("c1", "pizza")], [station("oven")]),
                          WorldState(), now=0.0)
    assert action.type == "WAIT"


def test_verified_zero_station_capacity_disables_that_station():
    state = ShopState().apply(verified(station_capacity_oven=0))
    planner = Planner(book(recipe("pizza", ("oven",))))
    planner.apply_constraints(cook_constraints(state))
    assert planner._capacity_for("oven_1") == 0
    action = planner.plan(obs([customer("c1", "pizza")], [station("oven_1")]),
                          WorldState(), now=0.0)
    assert action.type == "WAIT"
