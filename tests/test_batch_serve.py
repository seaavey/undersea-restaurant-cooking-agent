"""Batch serve: one action hands ready food to every customer it can.

The detector already reads all three order cards from one frame. Serving them
one per tick cost a post-gesture capture + detection per customer (~2.4 s
between serves on the 2026-11-23 round), so the third customer often left first.
These tests pin the batch contract:

    planner  -> one SERVE_CUSTOMER action with `params["serves"]`
    executor -> one gesture burst, one verification capture
    agent    -> one verdict per customer, never one verdict for the batch

Every observation here is constructed; none of this claims how the game reacts.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np

from core.action_executor import ActionExecutor, ExecutionResult
from core.cooking_scheduler import Action, Planner, Scheduler, WorldState
from core.layout_profile import LayoutProfile
from core.order_detector import GameObservation, OrderItem, OrderSlot, StationSlot
from core.recipe_engine import Recipe, RecipeBook, Step
from core.screen_capture import encode_png
from core.state_machine import CookingAgent
from core.types import Box, FrameRecord, Point

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------- helpers
def customer(cid: str, items: list[tuple[str, int]], deadline: float | None = None) -> OrderSlot:
    return OrderSlot(id=cid, order_box=Box(0, 0, 60, 120), tap_point=Point(30, 60),
                     items=[OrderItem(food=food, quantity=qty) for food, qty in items],
                     confidence=0.95, order_confidence=0.95,
                     deadline_fill=deadline,
                     deadline_confidence=0.9 if deadline is not None else 0.0)


def ready_obs(customers: list[OrderSlot], sources: dict[str, list[tuple[int, int]]]) -> GameObservation:
    observation = GameObservation(customers=customers, stations=[])
    observation.ready_sources = {food: [Point(x, y) for x, y in pts]
                                 for food, pts in sources.items()}
    observation.ready_items = sorted(observation.ready_sources)
    return observation


def book(*names: str) -> RecipeBook:
    recipes = RecipeBook(None)
    recipes.recipes = {
        name: Recipe(name=name,
                     steps=[Step("assign_station", {"station": "grill"}),
                            Step("serve", {"customer": "any"})],
                     validated=True)
        for name in names
    }
    return recipes


def planner(**cfg) -> Planner:
    return Planner(book("burger", "soda", "pizza", "fries"), cfg)


# ------------------------------------------------------------------- planner
def test_three_ready_customers_are_served_in_one_action():
    observation = ready_obs(
        [customer("c0", [("burger", 1)]), customer("c1", [("soda", 1)]),
         customer("c2", [("pizza", 1)])],
        {"burger": [(1115, 570)], "soda": [(256, 367)], "pizza": [(754, 559)]},
    )
    action = planner().plan(observation, WorldState(), now=0.0)

    assert action.type == "SERVE_CUSTOMER"
    serves = action.params["serves"]
    assert [s["customer"] for s in serves] == ["c0", "c1", "c2"]
    assert [s["item"] for s in serves] == ["burger", "soda", "pizza"]
    assert [s["source"] for s in serves] == [(1115, 570), (256, 367), (754, 559)]


def _state():
    return WorldState()


def test_batch_orders_serves_by_deadline():
    observation = ready_obs(
        [customer("c0", [("burger", 1)]), customer("c1", [("burger", 1)])],
        {"burger": [(1115, 570), (1305, 565)]},
    )
    action = planner().plan(observation, _state(), now=0.0,
                            deadline_hint={"c0": 900.0, "c1": 100.0})
    assert [s["customer"] for s in action.params["serves"]] == ["c1", "c0"]
    assert [s["source"] for s in action.params["serves"]] == [(1115, 570), (1305, 565)]


def test_one_serve_per_customer_per_batch():
    """A two-burger card is served across ticks, never twice in one burst."""
    observation = ready_obs(
        [customer("c0", [("burger", 2)]), customer("c1", [("soda", 1)])],
        {"burger": [(1115, 570), (1305, 565)], "soda": [(256, 367)]},
    )
    action = planner().plan(observation, _state(), now=0.0)
    assert [s["customer"] for s in action.params["serves"]] == ["c0", "c1"]
    assert [s["item"] for s in action.params["serves"]] == ["burger", "soda"]


def test_batch_never_reuses_one_ready_unit():
    """Two customers, one burger on the counter: only one can be served."""
    observation = ready_obs(
        [customer("c0", [("burger", 1)]), customer("c1", [("burger", 1)])],
        {"burger": [(1115, 570)]},
    )
    action = planner().plan(observation, _state(), now=0.0)
    assert action.type == "SERVE_CUSTOMER"
    assert action.customer == "c0"
    assert "serves" not in action.params, "a single serve keeps the one-target path"


def test_batch_respects_the_configured_cap():
    observation = ready_obs(
        [customer(f"c{i}", [("burger", 1)]) for i in range(3)],
        {"burger": [(1115, 570), (1305, 565), (1200, 560)]},
    )
    action = planner(max_serves_per_batch=2).plan(observation, _state(), now=0.0)
    assert len(action.params["serves"]) == 2


def test_single_ready_customer_keeps_the_old_single_serve_action():
    observation = ready_obs([customer("c0", [("burger", 1)])],
                            {"burger": [(1115, 570)]})
    action = planner().plan(observation, _state(), now=0.0)
    assert action.customer == "c0" and action.item == "burger"
    assert "serves" not in action.params


# ------------------------------------------------------------------ executor
class FakeCtrl:
    def __init__(self):
        self.sequences = []
        self.batches = []
        self.drags = []
        self.taps = []

    def screen_size(self):
        return (1612, 720)

    def drag(self, sx, sy, ex, ey, dur):
        self.drags.append((sx, sy, ex, ey, dur))

    def tap(self, x, y):
        self.taps.append((x, y))

    def tap_sequence(self, points, **kwargs):
        self.taps.extend(points)

    def drag_sequence(self, moves, duration_ms=280, delay_s=0.15):
        self.sequences.append([tuple(move) for move in moves])

    def drag_and_tap_batch(self, entries, duration_ms=280, delay_s=0.15, **kwargs):
        self.batches.append([(tuple(move), [tuple(p) for p in taps])
                             for move, taps in entries])


class CountingCapture:
    def __init__(self, frame):
        self.frame = frame
        self.calls = 0

    def capture(self):
        self.calls += 1
        return self.frame


def frames_with_patch(box: tuple[int, int, int, int]) -> tuple[FrameRecord, FrameRecord]:
    before = np.zeros((720, 1612, 3), dtype=np.uint8)
    after = before.copy()
    x, y, w, h = box
    after[y:y + h, x:x + w] = 255
    return (FrameRecord(png=encode_png(before), timestamp=1.0, width=1612, height=720),
            FrameRecord(png=encode_png(after), timestamp=2.0, width=1612, height=720))


def executor(ctrl, capture, **overrides) -> ActionExecutor:
    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")
    cfg = {"serve_gesture": "drag", "drag_duration_ms": 280,
           "action_settle_seconds": 0.0, "dry_run": False}
    cfg.update(overrides)
    ex = ActionExecutor(ctrl, capture, profile, config=cfg)
    ex.settle = 0.0
    ex.serve_batch_gap = 0.0
    return ex


BATCH_OBS = {
    "customers": [
        {"id": "c0", "box": {"x": 580, "y": 210, "w": 60, "h": 60}, "tap": [601, 241]},
        {"id": "c1", "box": {"x": 700, "y": 210, "w": 60, "h": 60}, "tap": [721, 241]},
        {"id": "c2", "box": {"x": 820, "y": 210, "w": 60, "h": 60}, "tap": [841, 241]},
    ],
    "ready_sources": {"burger": [[1115, 570]], "soda": [[256, 367]], "pizza": [[754, 559]]},
}


def batch_action() -> Action:
    return Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c1", "item": "soda", "source": [256, 367]},
        {"customer": "c2", "item": "pizza", "source": [754, 559]},
    ]})


def test_batch_serve_drags_each_pair_then_verifies_once():
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    result = executor(ctrl, capture).execute(batch_action(), BATCH_OBS, frame=before)

    assert ctrl.sequences == [[(1115, 570, 601, 241),
                               (256, 367, 721, 241),
                               (754, 559, 841, 241)]]
    assert ctrl.drags == []
    assert capture.calls == 1, "the whole batch is verified from one after-frame"
    assert result.ok is True and result.dispatched is True
    assert [entry["customer"] for entry in result.attempted] == ["c0", "c1", "c2"]


def test_batch_serve_refuses_every_drag_when_one_path_crosses_a_forbidden_box():
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    obs = {
        "customers": BATCH_OBS["customers"] + [
            {"id": "c3", "box": {"x": 1440, "y": 10, "w": 40, "h": 40}, "tap": [1462, 10]},
        ],
        "ready_sources": {**BATCH_OBS["ready_sources"], "fries": [[1462, 60]]},
    }
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c3", "item": "fries", "source": [1462, 60]},
    ]})
    result = executor(ctrl, capture).execute(action, obs, frame=before)

    assert result.ok is False
    assert "forbidden" in result.error
    assert ctrl.sequences == [] and ctrl.drags == []
    assert capture.calls == 0


def test_batch_serve_drops_a_second_drag_from_the_same_plate():
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c1", "item": "burger", "source": [1115, 570]},
    ]})
    result = executor(ctrl, capture).execute(action, BATCH_OBS, frame=before)

    assert ctrl.sequences == [[(1115, 570, 601, 241)]]
    assert [entry["customer"] for entry in result.attempted] == ["c0"]


def test_batch_serve_refuses_a_forbidden_item_before_any_input():
    """The single path checks action text; a batch must check every serve too."""
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c1", "item": "diamond", "source": [256, 367]},
    ]})
    result = executor(ctrl, capture, forbidden_templates=["diamond"]).execute(
        action, BATCH_OBS, frame=before)

    assert result.ok is False
    assert "transaction keyword" in result.error
    assert ctrl.sequences == [] and ctrl.drags == [] and ctrl.taps == []
    assert capture.calls == 0


def test_batch_serve_drops_a_second_serve_for_the_same_customer():
    """One card change cannot prove two hand-overs."""
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c0", "item": "soda", "source": [256, 367]},
    ]})
    result = executor(ctrl, capture).execute(action, BATCH_OBS, frame=before)

    assert ctrl.sequences == [[(1115, 570, 601, 241)]]
    assert [entry["customer"] for entry in result.attempted] == ["c0"]


def test_batch_serve_recreates_each_dish_right_after_its_drag():
    """Hand a dish over, then rebuild it in the same burst.

    The user's requirement: a burger given to a customer must be made again
    immediately, not once the counter is empty.
    """
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    obs = {**BATCH_OBS, "recreate_sequences": {"burger": [[900, 500]],
                                               "soda": [[280, 310]]}}
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c1", "item": "soda", "source": [256, 367]},
    ]})
    result = executor(ctrl, capture, recreate_on_serve=True).execute(action, obs, frame=before)

    assert result.ok is True
    assert ctrl.batches == [[((1115, 570, 601, 241), [(900, 500)]),
                             ((256, 367, 721, 241), [(280, 310)])]], (
        "each drag must be followed by its own recreate taps in one burst"
    )
    assert result.recreate_skipped == [], "every dish had a refill sequence"


def test_a_dish_without_a_refill_sequence_is_named_not_silently_dropped():
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    obs = {**BATCH_OBS, "recreate_sequences": {"burger": [[900, 500]]}}
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c1", "item": "soda", "source": [256, 367]},
    ]})
    result = executor(ctrl, capture, recreate_on_serve=True).execute(action, obs, frame=before)

    assert result.recreate_skipped == ["soda"]
    assert result.as_dict()["recreate_skipped"] == ["soda"]


def test_recreate_on_serve_false_sends_bare_drags_and_says_so():
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    obs = {**BATCH_OBS, "recreate_sequences": {"burger": [[900, 500]]}}
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c1", "item": "soda", "source": [256, 367]},
    ]})
    result = executor(ctrl, capture, recreate_on_serve=False).execute(action, obs, frame=before)

    assert ctrl.batches == []
    assert ctrl.sequences == [[(1115, 570, 601, 241), (256, 367, 721, 241)]]
    assert sorted(result.recreate_skipped) == ["burger", "soda"]


def test_a_forbidden_recreate_point_refuses_the_whole_batch():
    """A rebuild tap into the HUD must stop the burst before any drag."""
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    obs = {**BATCH_OBS, "recreate_sequences": {"burger": [[1460, 30]],   # forbidden box
                                               "soda": [[280, 310]]}}
    action = Action("SERVE_CUSTOMER", customer="c0", item="burger", params={"serves": [
        {"customer": "c0", "item": "burger", "source": [1115, 570]},
        {"customer": "c1", "item": "soda", "source": [256, 367]},
    ]})
    result = executor(ctrl, capture, recreate_on_serve=True).execute(action, obs, frame=before)

    assert result.ok is False
    assert "forbidden" in result.error
    assert ctrl.batches == [] and ctrl.sequences == [] and ctrl.drags == []
    assert capture.calls == 0


def test_an_identical_batch_is_suppressed_inside_the_dedupe_window():
    """A burst that just failed verification must not be re-sent immediately."""
    before, after = frames_with_patch((700, 220, 60, 40))
    ctrl, capture = FakeCtrl(), CountingCapture(after)
    ex = executor(ctrl, capture)

    first = ex.execute(batch_action(), BATCH_OBS, frame=before)
    second = ex.execute(batch_action(), BATCH_OBS, frame=before)

    assert first.dispatched is True
    assert second.dispatched is False
    assert second.error == "duplicate tap suppressed"
    assert ctrl.sequences == [[(1115, 570, 601, 241),
                               (256, 367, 721, 241),
                               (754, 559, 841, 241)]], "only the first burst was sent"


# --------------------------------------------------------------- state machine
class ScriptedDetector:
    def __init__(self, observations):
        self.observations = list(observations)
        self.i = 0
        self.tracker = SimpleNamespace(reset=lambda: None)

    def detect(self, frame=None):
        observation = self.observations[min(self.i, len(self.observations) - 1)]
        self.i += 1
        return observation


def agent_with(before: GameObservation, after: GameObservation) -> CookingAgent:
    scheduler = Scheduler(Planner(book("burger", "soda", "pizza")))
    detector = ScriptedDetector([after])
    agent = CookingAgent(SimpleNamespace(capture=lambda: None), detector, scheduler,
                         SimpleNamespace(), {"round_seconds_default": 0, "session_seconds": 0})
    agent.observation = before
    return agent


def batch_verdicts_obs() -> tuple[GameObservation, GameObservation]:
    before = GameObservation(customers=[
        customer("c0", [("soda", 1)]),
        customer("c1", [("burger", 1)]),
        customer("c2", [("pizza", 1)]),
    ])
    after = GameObservation(customers=[
        customer("c0", []),          # soda consumed
        customer("c1", [("burger", 1)]),  # unchanged
        # c2 left the counter; service vs expiry is not distinguishable
    ])
    return before, after


def test_batch_serve_returns_one_verdict_per_customer():
    before, after = batch_verdicts_obs()
    agent = agent_with(before, after)
    execution = SimpleNamespace(
        after_frame=object(), dispatched=True,
        attempted=[{"customer": "c0", "item": "soda"},
                   {"customer": "c1", "item": "burger"},
                   {"customer": "c2", "item": "pizza"}],
    )
    action = Action("SERVE_CUSTOMER", customer="c0", item="soda",
                    params={"serves": execution.attempted})

    ok, note = agent._confirm_serve(action, execution=execution)

    assert ok is True
    assert "1/3 served" in note
    outcomes = {result["customer"]: result["outcome"] for result in agent._serve_results}
    assert outcomes == {"c0": "probable_success", "c1": "unknown", "c2": "unknown"}
    assert [r["customer"] for r in agent._serve_results if r["ok"]] == ["c0"]


def test_only_the_confirmed_customer_is_booked_as_delivered():
    before, after = batch_verdicts_obs()
    agent = agent_with(before, after)
    execution = SimpleNamespace(
        after_frame=object(), dispatched=True,
        attempted=[{"customer": "c0", "item": "soda"},
                   {"customer": "c1", "item": "burger"},
                   {"customer": "c2", "item": "pizza"}],
    )
    action = Action("SERVE_CUSTOMER", customer="c0", item="soda",
                    params={"serves": execution.attempted})
    ok, _ = agent._confirm_serve(action, execution=execution)
    confirmed = [(r["customer"], r["item"]) for r in agent._serve_results if r["ok"]]
    agent.scheduler.note_result(action, ok, served=confirmed)

    assert agent.scheduler.state.delivered == {"c0": {"soda": 1}}


def test_a_batch_exempts_every_served_customer_from_the_abandoned_count():
    agent = agent_with(GameObservation(customers=[]), GameObservation(customers=[]))
    agent._last_served_customers = {"c0", "c1"}
    agent._seen_customers = {"c0", "c1"}
    agent.observation = GameObservation(customers=[])

    agent._track_customer_exits()

    assert agent.abandoned == []
    assert agent._last_served_customers == set(), "both exemptions are spent"


def test_a_tick_whose_serve_vanished_the_card_books_no_abandonment():
    """The wiring test: `_ambiguous_served_customers` must be populated by the tick.

    Ticking a serve that the verifier calls `card_disappeared` and then seeing the
    same card still gone is one event, not two. Before this, the second tick
    logged `customer_abandoned` and `abandoned` counted the verifier's doubt
    (measured: 23 of 24 events within 1 s of a drag to that same slot).
    """
    before = ready_obs([customer("c0", [("burger", 1)]), customer("c1", [("burger", 1)])],
                       {"burger": [(1115, 570), (1305, 565)]})
    # c0's card is gone in the post-gesture frame: served or expired, not provable.
    after = GameObservation(customers=[customer("c1", [("burger", 1)])])
    scheduler = Scheduler(Planner(book("burger")))
    agent = CookingAgent(SimpleNamespace(capture=lambda: object()),
                         ScriptedDetector([before, after, after]),
                         scheduler, BatchExecutor(after_frame=object()),
                         {"round_seconds_default": 0, "session_seconds": 0})

    agent.step()                      # serve c0, verdict card_disappeared
    assert agent._serve_results and agent._serve_results[0]["evidence"] == "card_disappeared"
    assert agent._ambiguous_served_customers == {"c0"}

    agent.step()                      # the same card is still gone
    assert agent.abandoned == [], "a served customer is not an abandonment"
    assert agent.metrics["abandoned"] == 0
    assert [e["customer"] for e in agent.exits_ambiguous] == ["c0"]
    assert agent.metrics["exits_ambiguous"] == 1


# ------------------------------------------------------------- one whole tick
class BatchExecutor:
    """Stands in for the drag executor: one batch, one after-frame."""

    def __init__(self, after_frame):
        self.after_frame = after_frame
        self.calls = []

    def execute(self, action, obs_view=None, frame=None):
        self.calls.append(action)
        attempted = [{"customer": s["customer"], "item": s["item"],
                      "source": s["source"], "target": [0, 0]}
                     for s in (action.params or {}).get("serves", [])]
        return ExecutionResult(action=action, ok=True, changed=True, duration=0.0,
                               after_frame=self.after_frame, dispatched=True,
                               attempted=attempted)


def test_one_tick_counts_every_customer_in_the_batch():
    before = ready_obs(
        [customer("c0", [("burger", 1)]), customer("c1", [("burger", 1)])],
        {"burger": [(1115, 570), (1305, 565)]},
    )
    after = GameObservation(customers=[customer("c0", []), customer("c1", [])])
    scheduler = Scheduler(Planner(book("burger")))
    executor = BatchExecutor(after_frame=object())
    agent = CookingAgent(SimpleNamespace(capture=lambda: object()),
                         ScriptedDetector([before, after]), scheduler, executor,
                         {"round_seconds_default": 0, "session_seconds": 0})

    step = agent.step()

    assert step.action is not None and step.action.type == "SERVE_CUSTOMER"
    assert len(step.action.params["serves"]) == 2
    assert agent.metrics["serve_planned"] == 2
    assert agent.metrics["serve_dispatched"] == 2
    assert agent.metrics["serve_probable"] == 2
    assert agent.metrics["served"] == 2
    assert scheduler.state.delivered == {"c0": {"burger": 1}, "c1": {"burger": 1}}
    assert agent._last_served_customers == {"c0", "c1"}



def test_a_serve_action_logs_the_sources_the_detector_reported():
    """Instrumentation: a round log must show what was on the counter.

    Without it a repeated source point is indistinguishable from a consumed
    one, which is exactly the question the 2026-11-24 rounds could not answer
    (one soda source was dragged 7 times and still verified, so a blanket
    "never reuse a source" guard would be wrong).
    """
    agent = agent_with(GameObservation(customers=[]), GameObservation(customers=[]))
    agent.observation = ready_obs([customer("c0", [("soda", 1)])],
                                  {"soda": [(258, 367)],
                                   "pizza": [(754, 559), (754, 612)]})

    logged = agent._log_ready_sources()

    assert logged == {"soda": [[258, 367]], "pizza": [[754, 559], [754, 612]]}


def test_logging_sources_never_changes_a_decision():
    """It is instrumentation: the same observation must plan identically."""
    observation = ready_obs(
        [customer("c0", [("burger", 1)]), customer("c1", [("burger", 1)])],
        {"burger": [(1115, 570), (1305, 565)]},
    )
    agent = agent_with(GameObservation(customers=[]), GameObservation(customers=[]))
    agent.observation = observation
    before = planner().plan(observation, WorldState(), now=0.0)

    agent._log_ready_sources()
    after = planner().plan(observation, WorldState(), now=0.0)

    assert (before.type, before.params) == (after.type, after.params)


def test_the_logged_sources_are_the_ones_the_planner_saw_before_the_gesture():
    """The snapshot must be taken BEFORE the drag, not after the after-frame.

    Reading it after `_confirm_serve` logged the post-serve counter, so on the
    2026-11-24 12:27 round all 12 pizza drags looked like they came from a
    point the detector never reported. That was a capture-order bug in the
    instrumentation, not a planner bug.
    """
    before = ready_obs(
        [customer("c0", [("burger", 1)])],
        {"burger": [(1115, 570)], "pizza": [(754, 559), (754, 612)]},
    )
    after = GameObservation(customers=[customer("c0", [])])

    scheduler = Scheduler(Planner(book("burger", "pizza")))
    executor = BatchExecutor(after_frame=object())
    agent = CookingAgent(SimpleNamespace(capture=lambda: object()),
                         ScriptedDetector([before, after]), scheduler, executor,
                         {"round_seconds_default": 0, "session_seconds": 0})

    logged = {}
    agent.log = lambda kind, extra=None, **kw: logged.setdefault(kind, extra)
    agent.step()

    payload = logged["action"]["result"]
    assert payload["ready_sources"]["burger"] == [[1115, 570]], (
        "the snapshot must show what was on the counter before the serve"
    )
    assert payload["ready_sources"]["pizza"] == [[754, 559], [754, 612]]
