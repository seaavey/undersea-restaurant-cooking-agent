"""Pure deterministic replay coverage using hand-built observations."""
from tests.test_scheduler_rules import book, customer, recipe, station
from core.cooking_scheduler import Planner, Scheduler, WorldState
from core.order_detector import GameObservation


def test_replay_action_sequences_are_deterministic():
    frames = [
        GameObservation(customers=[customer("a", [("burger", 2)]), customer("b", [("soda", 1)])],
                        stations=[station("grill"), station("dispenser")]),
        GameObservation(customers=[customer("a", [("burger", 2)]), customer("b", [("soda", 1)])],
                        stations=[station("grill", "busy"), station("dispenser")], shortages=["onion"]),
        GameObservation(customers=[customer("a", [("burger", 2)]), customer("b", [("soda", 1)])],
                        stations=[station("grill", "ready", product="burger"), station("dispenser")]),
        GameObservation(customers=[customer("a", [("burger", 2)]), customer("b", [("soda", 1)])],
                        stations=[station("grill"), station("dispenser", "busy")]),
        GameObservation(customers=[customer("a", [("burger", 2)]), customer("b", [("soda", 1)])],
                        stations=[station("grill"), station("dispenser", "ready", product="soda")]),
    ]

    def run():
        planner = Planner(book(recipe("burger", ("grill",)), recipe("soda", ("dispenser",))))
        scheduler = Scheduler(planner, clock=type("Clock", (), {"now": lambda self: 0.0})())
        keys = []
        for frame in frames:
            action = scheduler.decide(frame)
            keys.append(action.key())
            if action.type in {"START_COOKING", "COLLECT_READY_ITEM", "SERVE_CUSTOMER"}:
                scheduler.note_result(action, True, now=0.0)
        return keys

    first, second = run(), run()
    assert first == second
    assert any(key.startswith("START_COOKING:") for key in first)
    assert any(key.startswith("COLLECT_READY_ITEM:") for key in first)
    assert all(key not in {"START_COOKING:grill:soda", "START_COOKING:dispenser:burger"} for key in first)


def test_delivered_items_are_not_served_again():
    planner = Planner(book(recipe("burger", ("grill",))))
    state = WorldState()
    state.note_delivered("a", "burger", 0.0)
    state.served.clear()
    observation = GameObservation(customers=[customer("a", [("burger", 1)])], ready_items=["burger"])
    assert planner.plan(observation, state, now=100.0).type != "SERVE_CUSTOMER"
