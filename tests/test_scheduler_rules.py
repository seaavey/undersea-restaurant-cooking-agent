"""Scheduler tests: station compatibility, multi-item orders, shortages, dedupe.

All observations here are constructed directly (no CV), so a pass proves the
*decision logic* only — never that the game behaves this way.
"""

from __future__ import annotations

from core.cooking_scheduler import Action, Planner, Scheduler, WorldState, station_family
from core.order_detector import GameObservation, OrderItem, OrderSlot, StationSlot
from core.recipe_engine import Recipe, RecipeBook, Step
from core.types import Box, Point


def station(sid: str, state: str = "idle", conf: float = 0.9, product: str | None = None) -> StationSlot:
    return StationSlot(id=sid, open_point=Point(10, 10), box=Box(0, 0, 40, 40), state=state,
                       progress=0.0, progress_confidence=0.9, product=product, confidence=conf)


def customer(cid: str, items: list[tuple[str, int]] | None = None,
             deadline: float | None = None) -> OrderSlot:
    pairs = [("burger", 1)] if items is None else items
    return OrderSlot(id=cid, order_box=Box(0, 0, 100, 200), tap_point=Point(50, 100),
                     items=[OrderItem(food=f, quantity=q) for f, q in pairs],
                     confidence=0.95, order_confidence=0.95, deadline_fill=deadline,
                     deadline_confidence=0.9 if deadline is not None else 0.0)


def recipe(name: str, stations: tuple[str, ...] = ("grill",), validated: bool = True,
           duration: float = 0.0) -> Recipe:
    steps = [Step("assign_station", {"station": s}) for s in stations]
    steps += [Step("assemble", {"item": name}), Step("serve", {"customer": "any"})]
    return Recipe(name=name, steps=steps, validated=validated, duration_hint=duration)


def book(*recipes: Recipe) -> RecipeBook:
    rb = RecipeBook(None)
    rb.recipes = {r.name: r for r in recipes}
    return rb


def obs(customers=None, stations=None, shortages=None) -> GameObservation:
    return GameObservation(customers=list(customers or []), stations=list(stations or []),
                           shortages=list(shortages or []))


def decide(planner: Planner, observation: GameObservation, now: float = 0.0,
           deadlines: dict[str, float] | None = None,
           session_remaining: float | None = None,
           state: WorldState | None = None) -> Action:
    st = state or WorldState()
    return planner.plan(observation, st, now=now, deadline_hint=deadlines,
                        session_remaining=session_remaining)


# ------------------------------------------------------------------ helpers
def test_station_family_splits_slot_index():
    assert station_family("oven_2") == "oven"
    assert station_family("grill") == "grill"


# ------------------------------------------------------- station serialization
def test_station_observation_serializes_target_box_for_action_verification():
    station_slot = station("grill")
    assert station_slot.as_dict()["box"] == {"x": 0, "y": 0, "w": 40, "h": 40}


def test_incompatible_station_is_never_used():
    """Soda needs a dispenser; an idle grill must not be tapped for it."""
    p = Planner(book(recipe("soda", stations=("dispenser",))))
    action = decide(p, obs([customer("c1", [("soda", 1)])], [station("grill")]))
    assert action.type == "WAIT", action


def test_family_prefix_matches_slot_id():
    p = Planner(book(recipe("pizza", stations=("oven",))))
    action = decide(p, obs([customer("c1", [("pizza", 1)])], [station("oven_2")]))
    assert action.type == "START_COOKING"
    assert action.station == "oven_2"


def test_locked_and_unknown_stations_are_skipped():
    p = Planner(book(recipe("burger")))
    for bad in ("locked", "unknown", "busy", "ready"):
        action = decide(p, obs([customer("c1")], [station("grill", state=bad)]))
        assert action.type != "START_COOKING", (bad, action)


def test_low_confidence_station_is_skipped():
    p = Planner(book(recipe("burger")))
    action = decide(p, obs([customer("c1")], [station("grill", conf=0.5)]))
    assert action.type == "WAIT"


def test_recipe_without_station_is_not_dispatched():
    """An example-style recipe that never names a station must not be guessed."""
    p = Planner(book(recipe("burger", stations=())))
    action = decide(p, obs([customer("c1")], [station("grill")]))
    assert action.type == "WAIT"


# --------------------------------------------------------------- quantities
def test_multi_item_order_cooks_one_dish_per_request():
    p = Planner(book(recipe("burger"), recipe("soda", stations=("dispenser",))))
    observation = obs([customer("c1", [("burger", 1), ("soda", 1)])],
                      [station("grill"), station("dispenser")])
    first = decide(p, observation)
    assert first.type == "START_COOKING"
    assert first.item in {"burger", "soda"}


def test_repeated_quantity_is_not_deduped_away():
    """burger x2 needs two jobs, but only one may be in flight at a time."""
    p = Planner(book(recipe("burger")))
    state = WorldState()
    observation = obs([customer("c1", [("burger", 2)])], [station("grill")])
    first = p.plan(observation, state, now=0.0)
    assert first.type == "START_COOKING"
    state.mark_job("grill", "burger", 0.0)
    second = p.plan(observation, state, now=1.0)
    assert second.type != "START_COOKING" or second.station != "grill"


def test_delivered_item_stops_being_served():
    p = Planner(book(recipe("burger")))
    state = WorldState()
    observation = obs([customer("c1")], [])
    observation.ready_items = ["burger"]
    assert p.plan(observation, state, now=0.0).type == "SERVE_CUSTOMER"
    state.note_delivered("c1", "burger", 0.0)
    state.served.clear()  # isolate the delivered-count path from the dedupe window
    assert p.plan(observation, state, now=100.0).type != "SERVE_CUSTOMER"


def test_duplicate_serve_is_suppressed_by_window():
    p = Planner(book(recipe("burger")))
    state = WorldState()
    observation = obs([customer("c1")], [])
    observation.ready_items = ["burger"]
    state.note_delivered("c1", "burger", 10.0)
    assert p.plan(observation, state, now=11.0).type != "SERVE_CUSTOMER"


# ------------------------------------------------------------------ urgency
def test_ready_customer_is_served_before_background_opening_prep():
    p = Planner(book(recipe("burger")), {"opening_prep": True})
    observation = obs([customer("c1")], [station("grill")])
    observation.ready_items = ["burger"]

    action = p.plan(observation, WorldState(), now=0.0, deadline_hint={"c1": 950.0})

    assert action.type == "SERVE_CUSTOMER"
    assert action.customer == "c1"


def test_most_urgent_customer_is_served_first():
    p = Planner(book(recipe("burger")))
    observation = obs([customer("c1"), customer("c2")], [])
    observation.ready_items = ["burger"]
    action = p.plan(observation, WorldState(), now=0.0, deadline_hint={"c1": 900.0, "c2": 100.0})
    assert action.type == "SERVE_CUSTOMER"
    assert action.customer == "c2"


def test_urgency_orders_cooking_too():
    p = Planner(book(recipe("burger")))
    observation = obs([customer("slow"), customer("urgent")], [station("grill")])
    action = p.plan(observation, WorldState(), now=0.0,
                    deadline_hint={"slow": 900.0, "urgent": 100.0})
    assert action.type == "START_COOKING"
    assert action.customer == "urgent"


# ----------------------------------------------------------------- stations
def test_all_slots_busy_means_no_cooking():
    p = Planner(book(recipe("burger")))
    state = WorldState()
    state.mark_job("grill", "burger", 0.0)
    action = p.plan(obs([customer("c1")], [station("grill", state="busy")]), state, now=1.0)
    assert action.type == "WAIT"


def test_ready_food_is_collected_before_cooking():
    p = Planner(book(recipe("burger")))
    action = decide(p, obs([customer("c1")], [station("grill", state="ready", product="burger")]))
    assert action.type == "COLLECT_READY_ITEM"
    assert action.reason == "burn_prevention"


def test_collect_clears_the_station_job():
    p = Planner(book(recipe("burger")))
    scheduler = Scheduler(p)
    collect = Action("COLLECT_READY_ITEM", station="grill", item="burger")
    scheduler.state.mark_job("grill", "burger", 0.0)
    scheduler.note_result(collect, True)
    assert scheduler.state.job_for("grill") is None


# ---------------------------------------------------------------- capacity
def test_verified_station_capacity_is_respected():
    p = Planner(book(recipe("burger")))
    p.apply_constraints(type("C", (), {"station_capacity": {"grill": 1}})())
    state = WorldState()
    state.mark_job("grill", "burger", 0.0)
    action = p.plan(obs([customer("c2")], [station("grill")]), state, now=1.0)
    assert action.type == "WAIT"


def test_unknown_capacity_does_not_restrict():
    p = Planner(book(recipe("burger")))
    p.apply_constraints(type("C", (), {"station_capacity": {}})())
    state = WorldState()
    state.mark_job("oven", "x", 0.0)
    action = p.plan(obs([customer("c1")], [station("grill")]), state, now=1.0)
    assert action.type == "START_COOKING"


# --------------------------------------------------------------- unlocking
def test_locked_food_is_not_scheduled():
    p = Planner(book(recipe("burger"), recipe("pizza", stations=("oven",))))
    p.apply_constraints(type("C", (), {"unlocked_foods": {"burger"}})())
    action = p.plan(obs([customer("c1", [("pizza", 1)])], [station("oven")]),
                    WorldState(), now=0.0)
    assert action.type == "WAIT"


def test_unknown_unlocks_do_not_restrict():
    p = Planner(book(recipe("pizza", stations=("oven",))))
    p.apply_constraints(type("C", (), {"unlocked_foods": None})())
    action = p.plan(obs([customer("c1", [("pizza", 1)])], [station("oven")]),
                    WorldState(), now=0.0)
    assert action.type == "START_COOKING"


# --------------------------------------------------------------- round clock
def test_round_seconds_limits_a_long_recipe():
    p = Planner(book(recipe("burger", duration=20.0)))
    p.apply_constraints(type("C", (), {"round_seconds": 10.0})())
    action = p.plan(obs([customer("c1")], [station("grill")]), WorldState(), now=0.0)
    assert action.type == "WAIT"


# --------------------------------------------------------------- shortages
def test_shortage_banner_is_recorded_on_the_world_state():
    p = Planner(book(recipe("burger")))
    state = WorldState()
    p.plan(obs([customer("c1")], [station("grill")], shortages=["bawang_bombai"]), state, now=0.0)
    assert state.shortages == ["bawang_bombai"]


def test_shortage_does_not_invent_a_substitute():
    """A shortage never rewrites the order into a different dish."""
    p = Planner(book(recipe("burger"), recipe("fries", stations=("fryer",))))
    action = p.plan(obs([customer("c1", [("burger", 1)])], [station("fryer")],
                        shortages=["bawang_bombai"]), WorldState(), now=0.0)
    assert action.type == "WAIT"


def test_repeated_failures_back_off_then_reobserve():
    p = Planner(book(recipe("burger")))
    scheduler = Scheduler(p)
    observation = obs([customer("c1")], [station("grill")])
    first = scheduler.decide(observation)
    assert first.type == "START_COOKING"
    scheduler.note_result(first, False)
    scheduler.decide(observation)
    scheduler.note_result(first, False)
    third = scheduler.decide(observation)
    assert third.type == "REOBSERVE"


def test_backoff_expires_so_the_agent_retries():
    p = Planner(book(recipe("burger")))
    p.retry_backoff_seconds = 5.0
    scheduler = Scheduler(p)
    observation = obs([customer("c1")], [station("grill")])
    action = scheduler.decide(observation)
    scheduler.note_result(action, False)
    scheduler.decide(observation)
    scheduler.note_result(action, False)
    assert scheduler.decide(observation).type == "REOBSERVE"
    later = scheduler.clock.now() + 10.0
    assert scheduler.state.is_blocked("START_COOKING:grill:burger", later) is False


# ------------------------------------------------------------- validation
def test_unvalidated_recipe_never_cooks():
    p = Planner(book(recipe("burger", validated=False)))
    assert decide(p, obs([customer("c1")], [station("grill")])).type == "WAIT"


def test_unknown_order_is_not_cooked():
    p = Planner(book(recipe("burger")))
    action = decide(p, obs([customer("c1", [])], [station("grill")]))
    assert action.type == "WAIT"


# ------------------------------------------------------- capacity mismatch
def test_observed_customers_beyond_shop_capacity_is_flagged():
    p = Planner(book(recipe("burger")))
    p.apply_constraints(type("C", (), {"max_customers": 1})())
    p.plan(obs([customer("c1"), customer("c2")], []), WorldState(), now=0.0)
    assert p.capacity_mismatch == 1


def test_ready_food_never_matches_a_longer_unknown_prefix():
    planner = Planner(book(recipe("fries", stations=("fryer",))))
    observation = obs([customer("c1", [("fries", 1)])])
    # `fries_burnt` is a distinct, unknown item; the `_row2` suffix is only a
    # harvest artefact of the same dish and must fold back to `fries`.
    observation.ready_items = ["fries_burnt"]
    assert decide(planner, observation).type == "WAIT"
    observation.ready_items = ["fries_row2"]
    action = decide(planner, observation)
    assert action.type == "SERVE_CUSTOMER" and action.item == "fries"
    observation.ready_items = ["french_fries"]  # known canonical alias
    action = decide(planner, observation)
    assert action.type == "SERVE_CUSTOMER" and action.item == "fries"


# --------------------------------------------------- background stocking order
def test_stocking_follows_what_the_round_already_serves_when_nothing_is_queued():
    """No queued order: prefer the dish this round has actually delivered."""
    p = Planner(book(recipe("pizza", stations=("oven",)),
                     recipe("soda", stations=("soda",))),
                {"proactive_prep": True, "opening_prep": False})
    observation = obs([], [station("oven"), station("soda")])
    observation.ready_items = []
    state = WorldState()
    state.total_served = {"pizza": 7}

    action = p.plan(observation, state, now=0.0, session_remaining=100.0)

    assert action.type == "START_COOKING" and action.item == "pizza"


def test_stocking_order_is_deterministic_with_no_demand_and_no_history():
    p = Planner(book(recipe("pizza", stations=("oven",)),
                     recipe("soda", stations=("soda",))),
                {"proactive_prep": True, "opening_prep": False})
    observation = obs([], [station("oven"), station("soda")])
    observation.ready_items = []

    first = decide(p, observation, session_remaining=100.0)
    second = decide(p, observation, session_remaining=100.0)

    assert (first.type, first.item) == (second.type, second.item)
