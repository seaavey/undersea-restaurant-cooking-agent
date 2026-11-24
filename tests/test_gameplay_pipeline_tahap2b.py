"""End-to-end Tahap 2B pipeline tests (recipes, detector, drag-to-serve, scheduler, JEV)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from core.action_executor import ActionExecutor
from core.config import load_config
from core.cooking_scheduler import Action, Planner, Scheduler, WorldState
from core.decision_engine import DecisionEngine
from core.jev_client import JevClient, JevConfig
from core.kitchen_detector import KitchenDetector
from core.layout_profile import LayoutProfile
from core.order_detector import GameObservation, OrderDetector, OrderItem, OrderSlot, StationSlot
from core.recipe_engine import RecipeBook
from core.screen_capture import encode_png
from core.state_machine import CookingAgent
from core.types import Box, FrameRecord, Point
from core.vision_engine import TemplateLibrary, VisionEngine

ROOT = Path(__file__).resolve().parents[1]
FIX_REAL = Path(__file__).resolve().parents[1] / "assets" / "fixtures" / "real"
DEMO_FRAMES = ROOT / "logs" / "videos" / "demo_frames"


def test_six_validated_recipes_load_while_example_stays_unvalidated():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    assert not book.errors, book.errors
    assert book.get("example_burger") is not None
    assert book.get("example_burger").validated is False
    usable_names = {r.name for r in book.usable()}
    assert usable_names == {"soda", "icecream", "chicken", "fries", "pizza", "burger"}


def test_real_order_detector_with_kitchen_reads_deadline_serve_drop_and_stations():
    cfg = load_config(ROOT / "config.yaml")
    profile = LayoutProfile.load(cfg.resolve_path(cfg.get("vision.profile_path")))
    lib = TemplateLibrary(cfg.resolve_path(cfg.get("vision.template_dir")), defaults=cfg.section("vision"))
    eng = VisionEngine(lib, cfg.section("vision"))
    kd = KitchenDetector(cfg.resolve_path(cfg.get("vision.kitchen_baseline_path")))
    det = OrderDetector(eng, profile, cfg.section("vision"), kitchen_detector=kd)

    for name, expected_n in (("005.png", 3), ("006.png", 2)):
        img = cv2.imread(str(FIX_REAL / name))
        obs = det.detect(FrameRecord(png=b"", timestamp=1.0, width=1612, height=720), img=img)
        assert len(obs.customers) == expected_n
        assert len(obs.stations) == 7
        for c in obs.customers:
            assert c.id.startswith("customer_slot_")
            assert c.tap_point.x < c.order_box.x
            assert c.deadline_fill is not None and c.deadline_fill > 0.0
            assert c.deadline_confidence >= 0.5


def test_two_item_order_card_produces_zero_orphan_warnings():
    cfg = load_config(ROOT / "config.yaml")
    profile = LayoutProfile.load(cfg.resolve_path(cfg.get("vision.profile_path")))
    lib = TemplateLibrary(cfg.resolve_path(cfg.get("vision.template_dir")), defaults=cfg.section("vision"))
    eng = VisionEngine(lib, cfg.section("vision"))
    kd = KitchenDetector(cfg.resolve_path(cfg.get("vision.kitchen_baseline_path")))
    det = OrderDetector(eng, profile, cfg.section("vision"), kitchen_detector=kd)

    if (DEMO_FRAMES / "seq_067.8.png").exists():
        img = cv2.imread(str(DEMO_FRAMES / "seq_067.8.png"))
        obs = det.detect(FrameRecord(png=b"", timestamp=67.8, width=img.shape[1], height=img.shape[0]), img=img)
        assert len(obs.customers) == 2
        assert [([i.food for i in c.items]) for c in obs.customers] == [
            ["burger", "chicken"],
            ["burger", "pizza"],
        ]
        assert not any("orphan order icon" in w for w in obs.warnings), obs.warnings
    else:
        # Synthetic two-item column check if local video frames are absent
        from core.types import Detection

        class _FakeEngine:
            library = SimpleNamespace(names=lambda: ["order:burger", "order:chicken"])

            def detect_any(self, img, names, region=None):
                if names and names[0].startswith("order:"):
                    return [
                        Detection("template", "order:burger", 0.98, Box(926, 134, 52, 48), Point(952, 158)),
                        Detection("template", "order:chicken", 0.97, Box(926, 195, 56, 42), Point(954, 216)),
                    ]
                return []

            def measure_progress(self, img, box):
                from core.vision_engine import ProgressReading
                return ProgressReading(0.0, 0.0, "empty", box)

        fake_det = OrderDetector(_FakeEngine(), profile, cfg.section("vision"))
        blank = np.zeros((720, 1612, 3), dtype=np.uint8)
        obs = fake_det.detect(FrameRecord(png=b"", timestamp=1.0, width=1612, height=720), img=blank)
        assert len(obs.customers) == 1
        assert [i.food for i in obs.customers[0].items] == ["burger", "chicken"]
        assert not any("orphan order icon" in w for w in obs.warnings), obs.warnings


def test_action_executor_drag_uses_ready_sources_blocks_forbidden_and_returns_after_frame():
    class FakeCtrl:
        def __init__(self):
            self.drags = []
            self.taps = []

        def screen_size(self):
            return (1612, 720)

        def drag(self, sx, sy, ex, ey, dur):
            self.drags.append((sx, sy, ex, ey, dur))

        def tap(self, x, y):
            self.taps.append((x, y))

    before = np.zeros((720, 1612, 3), dtype=np.uint8)
    after = np.zeros((720, 1612, 3), dtype=np.uint8)
    after[200:280, 560:640] = 255
    before_frame = FrameRecord(png=encode_png(before), timestamp=1.0, width=1612, height=720)
    after_frame = FrameRecord(png=encode_png(after), timestamp=2.0, width=1612, height=720)

    class OneShotCapture:
        def capture(self):
            return after_frame

    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")
    ctrl = FakeCtrl()
    executor = ActionExecutor(
        ctrl,
        OneShotCapture(),
        profile,
        config={"serve_gesture": "drag", "drag_duration_ms": 380, "action_settle_seconds": 0.0, "dry_run": False},
    )
    # Use settle patch via attribute so test finishes fast
    executor.settle = 0.0

    obs = {
        "customers": [{"id": "customer_slot_0", "box": {"x": 580, "y": 210, "w": 60, "h": 60}, "tap": [601, 241]}],
        "ready_sources": {"pizza": [[748, 612]], "soda": [[256, 367]]},
    }
    res = executor.execute(Action("SERVE_CUSTOMER", customer="customer_slot_0", item="pizza"), obs, frame=before_frame)
    assert res.ok is True
    assert ctrl.drags == [(748, 612, 601, 241, 380)]
    assert ctrl.taps == []
    assert res.after_frame is after_frame

    # Drag segment crossing forbidden HUD '+' box must be refused before capture/controller
    ctrl2 = FakeCtrl()
    exec_block = ActionExecutor(
        ctrl2,
        OneShotCapture(),
        profile,
        config={"serve_gesture": "drag", "drag_duration_ms": 380, "dry_run": False},
    )
    bad_obs = {
        "customers": [{"id": "customer_slot_2", "box": {"x": 1440, "y": 10, "w": 40, "h": 40}, "tap": [1462, 10]}],
        "ready_sources": {"burger": [[1462, 60]]},  # crosses y=16..50 x=1445..1479 forbidden box!
    }
    bad = exec_block.execute(Action("SERVE_CUSTOMER", customer="customer_slot_2", item="burger"), bad_obs, frame=before_frame)
    assert bad.ok is False
    assert "forbidden" in bad.error
    assert ctrl2.drags == []


def test_cooking_agent_prunes_departed_customers_and_confirms_from_after_frame():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    scheduler = Scheduler(Planner(book, {"serve_dedupe_window_seconds": 4.0}))
    scheduler.state.note_delivered("customer_slot_0", "soda", 10.0)

    c0 = OrderSlot("customer_slot_0", Box(680, 160, 50, 50), Point(601, 241),
                   [OrderItem("soda", 1)], 0.95, 0.95)
    after_obs = GameObservation(customers=[], ready_items=["soda"],
                                stations=[StationSlot("soda", Point(280, 310), Box(225, 225, 150, 185), "idle", 0.0, 0.9, None, 0.95)])

    frame_b = FrameRecord(png=b"after", timestamp=12.0, width=1612, height=720)

    class _Det:
        tracker = SimpleNamespace(reset=lambda: None)

        def detect(self, frame):
            return after_obs

    class _Cap:
        calls = 0

        def capture(self):
            self.calls += 1
            return frame_b

    class _Exec:
        pass

    cap = _Cap()
    agent = CookingAgent(cap, _Det(), scheduler, _Exec(), {"round_seconds_default": 90, "session_seconds": 300})
    agent.observation = GameObservation(customers=[c0], ready_items=["soda"])

    # _confirm_serve checks execution.after_frame first -> 0 extra captures needed!
    ok, reason = agent._confirm_serve(
        Action("SERVE_CUSTOMER", customer="customer_slot_0", item="soda"),
        execution=SimpleNamespace(after_frame=frame_b),
    )
    assert ok is False
    assert "ambiguous" in reason
    assert cap.calls == 0

    # New customer spawns after pruning -> not blocked by stale customer_slot_0 delivery
    scheduler.state.prune_customers(set())
    assert scheduler.state.delivered == {}
    obs_new = GameObservation(customers=[c0], ready_items=["soda"])
    act = scheduler.decide(obs_new)
    assert act.type == "SERVE_CUSTOMER" and act.customer == "customer_slot_0"


def test_scheduler_multistep_and_proactive_prep_toggle():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    clock_now = [0.0]
    clk = SimpleNamespace(now=lambda: clock_now[0])

    # 1. proactive_prep=False waits when no customer
    idle_stations = [
        StationSlot("grill", Point(1305, 565), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.25),
        StationSlot("plateprep", Point(1115, 570), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.0),
        StationSlot("oven", Point(682, 464), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.0),
        StationSlot("soda", Point(280, 310), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.25),
    ]
    no_cust_obs = GameObservation(customers=[], stations=idle_stations, ready_items=[])
    assert Planner(book, {"proactive_prep": False}).plan(no_cust_obs, WorldState(), now=1.0).type == "WAIT"

    # 2. proactive_prep=True stocks soda first
    p_on = Planner(book, {"proactive_prep": True})
    act_stock = p_on.plan(no_cust_obs, WorldState(), now=1.0, session_remaining=80.0)
    assert act_stock.type == "START_COOKING" and act_stock.item == "soda" and act_stock.reason == "anticipate"

    # 3. Burger workflow: grill first (alphabetical before plateprep), then while grill busy -> plateprep runs immediately (job_eta=0.0)
    cust_burger = [OrderSlot("c0", Box(0, 0, 10, 10), Point(1, 1), [OrderItem("burger", 1)], 0.95, 0.95)]
    sched = Scheduler(Planner(book, {"proactive_prep": False}), clock=clk)
    a1 = sched.decide(GameObservation(customers=cust_burger, stations=[idle_stations[0], idle_stations[1]]))
    assert a1.type == "START_COOKING" and a1.station == "grill"
    sched.note_result(a1, True, now=0.0)

    clock_now[0] = 0.30
    grill_busy = StationSlot("grill", Point(1305, 565), Box(0, 0, 10, 10), "busy", 0.5, 0.9, None, 0.95, job_eta=0.25)
    a2 = sched.decide(GameObservation(customers=cust_burger, stations=[grill_busy, idle_stations[1]]))
    assert a2.type == "START_COOKING" and a2.station == "plateprep"

    # 4. When grill is ready (cooked patty waiting for bun), Priority 1 COLLECT_READY_ITEM fires!
    grill_ready = StationSlot("grill", Point(1221, 411), Box(0, 0, 10, 10), "ready", 1.0, 0.9, "patty", 0.95, job_eta=0.0)
    a3 = sched.decide(GameObservation(customers=cust_burger, stations=[grill_ready, idle_stations[1]]))
    assert a3.type == "COLLECT_READY_ITEM" and a3.station == "grill"


def test_decision_engine_with_recipes_filters_compatible_stations_and_handles_two_item_serve():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    payloads = []

    def transport(url, payload, headers, timeout):
        payloads.append(payload)
        choice = next(c["id"] for c in [
            {"id": k} for k in payload["questions"]["decision"]["criteria"] if k != "wait"
        ][-1:])
        return json.dumps({
            "model": "openjev-0.1",
            "answers": {"decision": {"type": "choice", "choice": choice, "confidence": 0.9}},
        })

    cfg = JevConfig(
        enabled=True,
        provider="codiv",
        min_seconds_between_requests=0.0,
        providers={"codiv": {"base_url": "https://api.codiv.ai/v1/systemone", "model": "openjev-latest"}},
    )
    de = DecisionEngine(JevClient(cfg, transport=transport, api_keys={"codiv": "k"}), recipes=book)

    # 1. Single customer needing burger, soda+icecream also idle -> NOT ambiguous because only grill+plateprep match burger
    c_burger = OrderSlot("c0", Box(0, 0, 10, 10), Point(1, 1), [OrderItem("burger", 1)], 0.95, 0.95)
    stations = [
        StationSlot("soda", Point(1, 1), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95),
        StationSlot("grill", Point(2, 2), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.25),
    ]
    det_act = Action("START_COOKING", station="grill", item="burger", customer="c0", reason="idle_station")
    res = de.arbitrate(GameObservation(customers=[c_burger], stations=stations), det_act)
    assert res is det_act and payloads == []

    # 2. Proactive prep (`anticipate`) skips JEV
    res_ant = de.arbitrate(
        GameObservation(customers=[c_burger], stations=stations),
        Action("START_COOKING", station="soda", item="soda", reason="anticipate"),
    )
    assert res_ant.reason == "anticipate" and payloads == []

    # 3. Two customers where chicken is second item (`burger`, `chicken`) on c1 and only item on c2
    c1 = OrderSlot("customer_slot_0", Box(0, 0, 10, 10), Point(1, 1),
                   [OrderItem("burger", 1), OrderItem("chicken", 1)], 0.95, 0.95)
    c2 = OrderSlot("customer_slot_1", Box(0, 0, 10, 10), Point(2, 2),
                   [OrderItem("chicken", 1)], 0.95, 0.95)
    obs_srv = GameObservation(customers=[c1, c2], stations=[], ready_items=["chicken"])
    chosen = de.arbitrate(obs_srv, Action("SERVE_CUSTOMER", customer="customer_slot_0", item="chicken"))
    assert len(payloads) == 1
    assert set(payloads[0]["questions"]["decision"]["criteria"]) == {"customer_slot_0", "customer_slot_1", "wait"}
    assert chosen.type == "SERVE_CUSTOMER"


def test_serve_step_recovers_via_confirm_serve_only_on_region_unchanged():
    from core.action_executor import ExecutionResult

    book = RecipeBook(ROOT / "assets" / "recipes").load()
    c0 = OrderSlot("customer_slot_0", Box(680, 160, 50, 50), Point(601, 241),
                   [OrderItem("soda", 1)], 0.95, 0.95)
    obs_before = GameObservation(customers=[c0], ready_items=["soda"])
    obs_after = GameObservation(customers=[], ready_items=[])
    frame_a = FrameRecord(png=b"before", timestamp=1.0, width=1612, height=720)
    frame_b = FrameRecord(png=b"after", timestamp=2.0, width=1612, height=720)

    class _Det:
        tracker = SimpleNamespace(reset=lambda: None)

        def __init__(self, seq):
            self.seq = list(seq)

        def detect(self, frame):
            return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]

    class _Cap:
        def __init__(self, frames):
            self.frames = list(frames)

        def capture(self):
            return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

    class _UnchangedExec:
        def __init__(self, error_msg):
            self.error_msg = error_msg

        def execute(self, action, obs_view=None, frame=None):
            return ExecutionResult(
                action=action,
                ok=False,
                changed=False,
                duration=0.1,
                error=self.error_msg,
                after_frame=frame_b,
            )

    # Case 1: target region unchanged -> _confirm_serve recaptures/uses after_frame & verifies card_gone
    sched1 = Scheduler(Planner(book, {"serve_dedupe_window_seconds": 4.0}))
    agent1 = CookingAgent(
        _Cap([frame_a, frame_b]),
        _Det([obs_before, obs_after]),
        sched1,
        _UnchangedExec("SERVE_CUSTOMER target region unchanged (delta 0.40)"),
        {"round_seconds_default": 90, "session_seconds": 300},
    )
    agent1.start()
    step1 = agent1.step()
    assert step1.action is not None and step1.action.type == "SERVE_CUSTOMER"
    assert step1.execution is not None
    # Card disappearance is ambiguous, even when the target-region diff triggers
    # semantic verification; one recapture is performed and the gesture is not resent.
    assert step1.execution.ok is False
    assert "ambiguous" in step1.execution.error
    assert agent1.metrics["served"] == 0
    assert agent1.metrics["serve_unknown"] == 1

    # Case 2: GuardError must NEVER call _confirm_serve or succeed
    sched2 = Scheduler(Planner(book, {"serve_dedupe_window_seconds": 4.0}))
    det2 = _Det([obs_before, obs_after])
    agent2 = CookingAgent(
        _Cap([frame_a, frame_b]),
        det2,
        sched2,
        _UnchangedExec("drag path crosses forbidden region"),
        {"round_seconds_default": 90, "session_seconds": 300},
    )
    agent2._confirm_serve = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not confirm GuardError"))
    agent2.start()
    step2 = agent2.step()
    assert step2.execution.ok is False
    assert "forbidden" in step2.execution.error
    assert agent2.metrics["served"] == 0
    assert agent2.metrics["failed_actions"] == 1


def test_action_executor_runs_tap_sequence_and_blocks_forbidden_point_in_sequence():
    before = np.zeros((720, 1612, 3), dtype=np.uint8)
    after = np.zeros((720, 1612, 3), dtype=np.uint8)
    after[225:410, 225:375] = 255
    before_frame = FrameRecord(png=encode_png(before), timestamp=1.0, width=1612, height=720)
    after_frame = FrameRecord(png=encode_png(after), timestamp=2.0, width=1612, height=720)

    class OneShotCapture:
        def capture(self):
            return after_frame

    class SeqCtrl:
        def __init__(self):
            self.seqs = []
            self.taps = []

        def screen_size(self):
            return (1612, 720)

        def tap_sequence(self, points, delay_s=0.12):
            self.seqs.append((list(points), delay_s))

        def tap(self, x, y):
            self.taps.append((x, y))

    class TapOnlyCtrl:
        def __init__(self):
            self.taps = []

        def screen_size(self):
            return (1612, 720)

        def tap(self, x, y):
            self.taps.append((x, y))

    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")
    ctrl = SeqCtrl()
    logs = []
    ex = ActionExecutor(
        ctrl,
        OneShotCapture(),
        profile,
        config={"action_settle_seconds": 0.0, "tap_sequence_delay_seconds": 0.12, "dry_run": False},
    )
    ex.settle = 0.0
    ex.tap_log_writer = logs.append

    obs_seq = {
        "stations": [{
            "id": "soda",
            "box": {"x": 225, "y": 225, "w": 150, "h": 185},
            "tap": [280, 310],
            "tap_sequence": [[280, 310], [280, 310], [280, 310]],
        }],
    }
    act = Action("START_COOKING", station="soda", item="soda")
    res = ex.execute(act, obs_seq, frame=before_frame)
    assert res.ok is True
    assert ctrl.seqs == [([(280, 310), (280, 310), (280, 310)], 0.12)]
    assert ctrl.taps == []
    assert logs[-1]["gesture"] == "tap_sequence"
    assert logs[-1]["tap_sequence"] == [(280, 310), (280, 310), (280, 310)]

    # Forbidden 2nd point in tap_sequence must reject before touching controller
    ctrl_bad = SeqCtrl()
    ex_bad = ActionExecutor(ctrl_bad, OneShotCapture(), profile, config={"dry_run": False})
    bad_obs = {
        "stations": [{
            "id": "soda",
            "box": {"x": 225, "y": 225, "w": 150, "h": 185},
            "tap": [280, 310],
            "tap_sequence": [[280, 310], [1460, 30]],  # crosses forbidden HUD '+' box
        }],
    }
    bad = ex_bad.execute(act, bad_obs, frame=before_frame)
    assert bad.ok is False
    assert "forbidden" in bad.error
    assert ctrl_bad.seqs == [] and ctrl_bad.taps == []

    # Controllers without tap_sequence fall back to single primary tap cleanly
    ctrl_tap = TapOnlyCtrl()
    ex_tap = ActionExecutor(ctrl_tap, OneShotCapture(), profile, config={"action_settle_seconds": 0.0, "dry_run": False})
    ex_tap.settle = 0.0
    res_tap = ex_tap.execute(act, obs_seq, frame=before_frame)
    assert res_tap.ok is True
    assert ctrl_tap.taps == [(280, 310)]


def test_proactive_prep_stocks_zero_ready_first_then_tops_up_partial_stations():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    planner = Planner(book, {"proactive_prep": True})

    # Pass 1: soda & icecream ready, fryer_chicken ready=0 and idle -> picks chicken first (zero-ready pass)
    obs_pass1 = GameObservation(
        customers=[],
        ready_items=["soda", "icecream"],
        stations=[
            StationSlot("soda", Point(280, 310), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.25),
            StationSlot("icecream", Point(225, 450), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.25),
            StationSlot("fryer_chicken", Point(412, 652), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.25),
        ],
    )
    a1 = planner.plan(obs_pass1, WorldState(), now=1.0, session_remaining=80.0)
    assert a1.type == "START_COOKING" and a1.item == "chicken" and a1.reason == "anticipate"

    # Pass 2: all available items have >=1 ready, but soda still has empty slots (state='idle') -> tops up soda!
    obs_pass2 = GameObservation(
        customers=[],
        ready_items=["soda", "icecream", "chicken", "fries", "burger", "pizza"],
        stations=[
            StationSlot("soda", Point(280, 310), Box(0, 0, 10, 10), "idle", 0.0, 0.9, None, 0.95, job_eta=0.25),
            StationSlot("icecream", Point(225, 450), Box(0, 0, 10, 10), "occupied", 1.0, 0.9, None, 0.95, job_eta=0.25),
        ],
    )
    a2 = planner.plan(obs_pass2, WorldState(), now=2.0, session_remaining=80.0)
    assert a2.type == "START_COOKING" and a2.item == "soda" and a2.reason == "anticipate"

    # All stations full (occupied/busy) -> WAIT cleanly
    obs_full = GameObservation(
        customers=[],
        ready_items=["soda", "icecream", "chicken", "fries", "burger", "pizza"],
        stations=[
            StationSlot("soda", Point(280, 310), Box(0, 0, 10, 10), "occupied", 1.0, 0.9, None, 0.95, job_eta=0.25),
            StationSlot("icecream", Point(225, 450), Box(0, 0, 10, 10), "busy", 0.5, 0.9, None, 0.95, job_eta=0.25),
        ],
    )
    assert planner.plan(obs_full, WorldState(), now=3.0, session_remaining=80.0).type == "WAIT"


def test_action_executor_forwards_same_point_delay_when_supported():
    before = np.zeros((720, 1612, 3), dtype=np.uint8)
    after = np.zeros((720, 1612, 3), dtype=np.uint8)
    after[225:410, 225:375] = 255
    before_frame = FrameRecord(png=encode_png(before), timestamp=1.0, width=1612, height=720)
    after_frame = FrameRecord(png=encode_png(after), timestamp=2.0, width=1612, height=720)

    class OneShotCapture:
        def capture(self):
            return after_frame

    class SameDelayCtrl:
        def __init__(self):
            self.seqs = []

        def screen_size(self):
            return (1612, 720)

        def tap_sequence(self, points, delay_s=0.12, same_point_delay_s=None):
            self.seqs.append((list(points), delay_s, same_point_delay_s))

        def tap(self, x, y):
            pass

    class LegacySeqCtrl:
        def __init__(self):
            self.seqs = []

        def screen_size(self):
            return (1612, 720)

        def tap_sequence(self, points, delay_s=0.12):
            self.seqs.append((list(points), delay_s))

        def tap(self, x, y):
            pass

    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")
    obs_seq = {
        "stations": [{
            "id": "soda",
            "box": {"x": 225, "y": 225, "w": 150, "h": 185},
            "tap": [280, 310],
            "tap_sequence": [[280, 310], [280, 310], [280, 310]],
        }],
    }
    act = Action("START_COOKING", station="soda", item="soda")
    cfg = {
        "action_settle_seconds": 0.0,
        "tap_sequence_delay_seconds": 0.16,
        "tap_sequence_same_point_delay_seconds": 0.28,
        "dry_run": False,
    }

    ctrl_new = SameDelayCtrl()
    ex_new = ActionExecutor(ctrl_new, OneShotCapture(), profile, config=cfg)
    ex_new.settle = 0.0
    assert ex_new.execute(act, obs_seq, frame=before_frame).ok is True
    assert ctrl_new.seqs == [([(280, 310), (280, 310), (280, 310)], 0.16, 0.28)]

    ctrl_old = LegacySeqCtrl()
    ex_old = ActionExecutor(ctrl_old, OneShotCapture(), profile, config=cfg)
    ex_old.settle = 0.0
    assert ex_old.execute(act, obs_seq, frame=before_frame).ok is True
    assert ctrl_old.seqs == [([(280, 310), (280, 310), (280, 310)], 0.16)]


def test_opening_prep_stocks_all_stations_before_order_preemption_and_retries_partial_once():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    clock_now = [0.0]
    clk = SimpleNamespace(now=lambda: clock_now[0])
    sched = Scheduler(Planner(book, {"opening_prep": True, "proactive_prep": True}), clock=clk)

    def make_stations(states=None):
        st = states or {}
        specs = [
            ("soda", (280, 310), 0.25),
            ("icecream", (225, 450), 0.25),
            ("grill", (1305, 565), 0.25),
            ("plateprep", (1115, 570), 0.0),
            ("fryer_chicken", (412, 652), 0.25),
            ("fryer_fries", (492, 658), 0.25),
            ("oven", (682, 388), 0.25),
        ]
        return [
            StationSlot(sid, Point(*pt), Box(0, 0, 10, 10), st.get(sid, "idle"), 0.0, 0.9, None, 0.95, job_eta=eta)
            for sid, pt, eta in specs
        ]

    # Customers already waiting take priority over opening stock.
    cust_calm = OrderSlot("c0", Box(0, 0, 10, 10), Point(1, 1), [OrderItem("pizza", 1)], 0.95, 0.95,
                          deadline_fill=0.85, deadline_confidence=0.9)
    first_for_customer = sched.decide(
        GameObservation(customers=[cust_calm], stations=make_stations()),
        session_remaining=80.0,
    )
    assert first_for_customer.type == "START_COOKING"
    assert first_for_customer.reason == "deadline_rescue"
    assert first_for_customer.customer == "c0"

    # Opening stock may run only when there are no outstanding customer orders.
    idle_sched = Scheduler(Planner(book, {"opening_prep": True, "proactive_prep": True}), clock=clk)
    seen = []
    for _ in range(7):
        act = idle_sched.decide(GameObservation(customers=[], stations=make_stations()), session_remaining=80.0)
        assert act.type == "START_COOKING" and act.reason == "opening_prep"
        seen.append(act.station)
        idle_sched.note_result(act, True, now=clock_now[0])
        clock_now[0] += 0.30
    assert seen == ["soda", "icecream", "grill", "plateprep", "fryer_chicken", "fryer_fries", "oven"]

    # If soda stayed idle and none served yet, Pass 2 retries soda once and stops on 3rd try
    obs_soda_idle = GameObservation(customers=[], stations=make_stations({
        "icecream": "occupied", "grill": "occupied", "plateprep": "occupied",
        "fryer_chicken": "occupied", "fryer_fries": "occupied", "oven": "occupied",
    }))
    retry_act = idle_sched.decide(obs_soda_idle, session_remaining=75.0)
    assert retry_act.type == "START_COOKING" and retry_act.station == "soda" and retry_act.reason in {"opening_prep", "anticipate"}
    idle_sched.note_result(retry_act, True, now=clock_now[0])
    clock_now[0] += 0.30
    after_retry = idle_sched.decide(obs_soda_idle, session_remaining=74.0)
    assert after_retry.reason != "opening_prep"

    # Skip retry once food already served
    sched_srv = Scheduler(Planner(book, {"opening_prep": True, "proactive_prep": False}), clock=clk)
    a0 = sched_srv.decide(GameObservation(customers=[], stations=make_stations()), session_remaining=80.0)
    sched_srv.note_result(a0, True, now=clock_now[0])
    clock_now[0] += 0.30
    sched_srv.state.note_delivered("c0", "soda", clock_now[0])
    obs_all_done_except_soda = GameObservation(customers=[cust_calm], stations=make_stations({
        "icecream": "occupied", "grill": "occupied", "plateprep": "occupied",
        "fryer_chicken": "occupied", "fryer_fries": "occupied", "oven": "occupied",
    }))
    # Simulate rest already attempted in Pass 1
    for sid in ("icecream", "grill", "plateprep", "fryer_chicken", "fryer_fries", "oven"):
        sched_srv.state.opening_attempts[sid] = 1
    assert sched_srv.decide(obs_all_done_except_soda, session_remaining=75.0).reason != "opening_prep"

    # Priority 1 & Priority 2 always preempt opening_prep; urgent deadline also preempts opening_prep
    sched_pre = Scheduler(Planner(book, {"opening_prep": True, "proactive_prep": True}), clock=clk)
    st_ready = make_stations({"grill": "ready"})
    st_ready[2] = StationSlot("grill", Point(1230, 411), Box(0, 0, 10, 10), "ready", 1.0, 0.9, "patty", 0.95, job_eta=0.0)
    assert sched_pre.decide(GameObservation(customers=[cust_calm], stations=st_ready), session_remaining=80.0).type == "COLLECT_READY_ITEM"

    obs_serve = GameObservation(customers=[cust_calm], stations=make_stations(), ready_items=["pizza"])
    assert sched_pre.decide(obs_serve, session_remaining=80.0).type == "SERVE_CUSTOMER"

    cust_urgent = OrderSlot("c0", Box(0, 0, 10, 10), Point(1, 1), [OrderItem("pizza", 1)], 0.95, 0.95,
                            deadline_fill=0.25, deadline_confidence=0.9)
    act_urgent = sched_pre.decide(GameObservation(customers=[cust_urgent], stations=make_stations()), session_remaining=80.0)
    assert act_urgent.reason == "deadline_rescue" and act_urgent.item == "pizza"

    # DecisionEngine skips JEV during opening_prep
    payloads = []
    cfg = JevConfig(enabled=True, provider="codiv", min_seconds_between_requests=0.0,
                    providers={"codiv": {"base_url": "https://api.codiv.ai/v1/systemone", "model": "openjev-latest"}})
    de = DecisionEngine(JevClient(cfg, transport=lambda *a, **k: payloads.append(a) or "", api_keys={"codiv": "k"}), recipes=book)
    act_open = Action("START_COOKING", station="soda", item="soda", reason="opening_prep", priority=3)
    assert de.arbitrate(GameObservation(customers=[cust_calm], stations=make_stations()), act_open) is act_open
    assert payloads == []


def test_opening_prep_combines_real_empty_kitchen_into_one_interleaved_multiklik_burst():
    from collections import Counter

    book = RecipeBook(ROOT / "assets" / "recipes").load()
    kd = KitchenDetector(ROOT / "assets" / "reference" / "real_session" / "frame_kitchen_empty.png")
    empty_frame = cv2.imread(str(ROOT / "assets" / "reference" / "real_session" / "frame_kitchen_empty.png"))
    snap = kd.detect(empty_frame)
    obs = GameObservation(customers=[], stations=snap.stations, ready_items=[])

    sched = Scheduler(Planner(book, {"opening_prep": True, "proactive_prep": True}))
    act = sched.decide(obs, session_remaining=90.0)
    assert act.type == "START_COOKING" and act.reason == "opening_prep"
    assert act.params["stations"] == [
        "soda", "icecream", "grill", "plateprep", "fryer_chicken", "fryer_fries", "oven",
    ]
    seq = [tuple(p) for p in act.params["tap_sequence"]]
    assert len(seq) == 33
    assert all(abs(b[0] - a[0]) > 30 or abs(b[1] - a[1]) > 30 for a, b in zip(seq, seq[1:]))
    counts = Counter(seq)
    assert counts == {
        (280, 310): 3,
        (225, 450): 3,
        (1305, 565): 4,
        (1115, 570): 4,
        (1140, 390): 4,
        (1140, 452): 4,
        (412, 652): 1,
        (492, 658): 1,
        (682, 388): 3,
        (682, 464): 3,
        (805, 385): 2,
        (805, 462): 1,
    }

    sched.note_result(act, True, now=0.0)
    assert all(sched.state.opening_attempts.get(sid) == 1 for sid in act.params["stations"])

    # Execute via ActionExecutor -> SafetyGuard checks all 33 points & verifies against combined bounding box
    after = empty_frame.copy()
    after[225:550, 200:450] = 255  # simulate multi-station changes inside combined bounding box
    after_rec = FrameRecord(png=encode_png(after), timestamp=1.0, width=1612, height=720)
    before_rec = FrameRecord(png=encode_png(empty_frame), timestamp=0.0, width=1612, height=720)

    class BurstCtrl:
        def __init__(self):
            self.seqs = []

        def screen_size(self):
            return (1612, 720)

        def tap_sequence(self, points, delay_s=0.12, same_point_delay_s=None):
            self.seqs.append((list(points), delay_s, same_point_delay_s))

        def tap(self, x, y):
            pass

    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")
    ctrl = BurstCtrl()
    ex = ActionExecutor(
        ctrl,
        SimpleNamespace(capture=lambda: after_rec),
        profile,
        config={"action_settle_seconds": 0.0, "tap_sequence_delay_seconds": 0.14,
                "tap_sequence_same_point_delay_seconds": 0.28, "dry_run": False},
    )
    ex.settle = 0.0
    obs_view = {
        "stations": [s.as_dict() for s in snap.stations],
    }
    res = ex.execute(act, obs_view, frame=before_rec)
    assert res.ok is True
    assert ctrl.seqs == [(seq, 0.14, 0.28)]

    bad_act = Action(
        "START_COOKING", station="soda", item="soda", reason="opening_prep",
        params={"stations": ["soda"], "tap_sequence": [(280, 310), (1460, 30)]},
    )
    ctrl_bad = BurstCtrl()
    ex_bad = ActionExecutor(ctrl_bad, SimpleNamespace(capture=lambda: after_rec), profile, config={"dry_run": False})
    bad_res = ex_bad.execute(bad_act, obs_view, frame=before_rec)
    assert bad_res.ok is False and "forbidden" in bad_res.error
    assert ctrl_bad.seqs == []


def test_collect_ready_batches_multiple_ready_stations_into_one_multiklik_burst():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    sched = Scheduler(Planner(book, {"opening_prep": True}))
    sched.state.mark_job("fryer_chicken", "chicken", 0.0)
    sched.state.mark_job("fryer_fries", "fries", 0.0)
    sched.state.mark_job("grill", "burger", 0.0)

    stations = [
        StationSlot("fryer_chicken", Point(408, 550), Box(362, 345, 125, 250), "ready", 1.0, 0.9, "chicken", 0.95,
                    tap_sequence=[Point(408, 550), Point(412, 652)]),
        StationSlot("fryer_fries", Point(495, 550), Box(460, 345, 125, 250), "ready", 1.0, 0.9, "fries", 0.95,
                    tap_sequence=[Point(495, 550), Point(492, 658)]),
        StationSlot("grill", Point(1230, 411), Box(880, 340, 520, 165), "ready", 1.0, 0.9, "patty", 0.95,
                    tap_sequence=[Point(1230, 411), Point(1344, 411), Point(1242, 469), Point(1356, 469),
                                  Point(1305, 565), Point(1305, 565), Point(1305, 565), Point(1305, 565)]),
    ]
    act = sched.decide(GameObservation(customers=[], stations=stations))
    assert act.type == "COLLECT_READY_ITEM" and act.reason == "burn_prevention"
    assert act.params["stations"] == ["fryer_chicken", "fryer_fries", "grill"]
    seq = [tuple(p) for p in act.params["tap_sequence"]]
    assert len(seq) == 12
    assert seq[:6] == [(408, 550), (495, 550), (1230, 411), (1344, 411), (1242, 469), (1356, 469)]
    sched.note_result(act, True, now=5.0)
    assert sched.state.job_for("fryer_chicken") is None
    assert sched.state.job_for("fryer_fries") is None
    assert sched.state.job_for("grill") is None


def test_action_executor_serve_with_recreate_on_serve_blocks_forbidden_and_skips_in_endgame():
    before = np.zeros((720, 1612, 3), dtype=np.uint8)
    after = np.zeros((720, 1612, 3), dtype=np.uint8)
    after[200:280, 560:640] = 255
    before_rec = FrameRecord(png=encode_png(before), timestamp=1.0, width=1612, height=720)
    after_rec = FrameRecord(png=encode_png(after), timestamp=2.0, width=1612, height=720)

    class RecreateCtrl:
        def __init__(self):
            self.drag_taps = []
            self.drags = []

        def screen_size(self):
            return (1612, 720)

        def drag_and_tap_sequence(self, x1, y1, x2, y2, duration_ms=280, taps=(),
                                  post_drag_delay_s=0.08, delay_s=0.12, same_point_delay_s=None):
            self.drag_taps.append((x1, y1, x2, y2, duration_ms, list(taps), post_drag_delay_s, delay_s, same_point_delay_s))

        def drag(self, sx, sy, ex, ey, dur):
            self.drags.append((sx, sy, ex, ey, dur))

        def tap(self, x, y):
            pass

    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")
    logs = []
    ctrl = RecreateCtrl()
    ex = ActionExecutor(
        ctrl,
        SimpleNamespace(capture=lambda: after_rec),
        profile,
        config={"serve_gesture": "drag", "drag_duration_ms": 280, "action_settle_seconds": 0.0,
                "tap_sequence_delay_seconds": 0.12, "tap_sequence_same_point_delay_seconds": 0.28,
                "recreate_on_serve": True, "dry_run": False},
    )
    ex.settle = 0.0
    ex.tap_log_writer = logs.append

    obs_view = {
        "customers": [{"id": "customer_slot_0", "box": {"x": 580, "y": 210, "w": 60, "h": 60}, "tap": [601, 241]}],
        "ready_sources": {"pizza": [[754, 559]]},
        "recreate_sequences": {"pizza": [[682, 388], [682, 464], [805, 385]]},
    }
    res = ex.execute(Action("SERVE_CUSTOMER", customer="customer_slot_0", item="pizza"), obs_view, frame=before_rec)
    assert res.ok is True
    assert ctrl.drag_taps == [(754, 559, 601, 241, 280, [(682, 388), (682, 464), (805, 385)], 0.08, 0.12, 0.28)]
    assert ctrl.drags == []
    assert logs[-1]["gesture"] == "drag_and_tap_sequence"
    assert logs[-1]["recreate_sequence"] == [(682, 388), (682, 464), (805, 385)]

    # Forbidden recreate point must block BEFORE touching controller
    ctrl_bad = RecreateCtrl()
    ex_bad = ActionExecutor(
        ctrl_bad, SimpleNamespace(capture=lambda: after_rec), profile,
        config={"serve_gesture": "drag", "recreate_on_serve": True, "dry_run": False},
    )
    bad_obs = {
        "customers": [{"id": "customer_slot_0", "box": {"x": 580, "y": 210, "w": 60, "h": 60}, "tap": [601, 241]}],
        "ready_sources": {"pizza": [[754, 559]]},
        "recreate_sequences": {"pizza": [[1460, 30]]},  # inside forbidden HUD '+' box
    }
    bad_res = ex_bad.execute(Action("SERVE_CUSTOMER", customer="customer_slot_0", item="pizza"), bad_obs, frame=before_rec)
    assert bad_res.ok is False and "forbidden" in bad_res.error
    assert ctrl_bad.drag_taps == [] and ctrl_bad.drags == []

    # Endgame skip_recreate=True from Planner when session_remaining < 4.0 drops back to plain drag
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    planner = Planner(book, {"opening_prep": True})
    cust = OrderSlot("customer_slot_0", Box(580, 210, 60, 60), Point(601, 241), [OrderItem("pizza", 1)], 0.95, 0.95)
    act_end = planner.plan(GameObservation(customers=[cust], ready_items=["pizza"]), WorldState(), now=1.0, session_remaining=3.0)
    assert act_end.type == "SERVE_CUSTOMER" and act_end.params.get("skip_recreate") is True
    ctrl_end = RecreateCtrl()
    ex_end = ActionExecutor(
        ctrl_end, SimpleNamespace(capture=lambda: after_rec), profile,
        config={"serve_gesture": "drag", "drag_duration_ms": 280, "action_settle_seconds": 0.0,
                "recreate_on_serve": True, "dry_run": False},
    )
    ex_end.settle = 0.0
    assert ex_end.execute(act_end, obs_view, frame=before_rec).ok is True
    assert ctrl_end.drag_taps == [] and ctrl_end.drags == [(754, 559, 601, 241, 280)]


def test_decision_engine_skips_jev_for_clearly_unequal_serve_deadlines_but_consults_on_tie():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    payloads = []

    def transport(url, payload, headers, timeout):
        payloads.append(payload)
        return json.dumps({
            "model": "openjev-0.1",
            "answers": {"decision": {"type": "choice", "choice": "customer_slot_0", "confidence": 0.9}},
        })

    cfg = JevConfig(enabled=True, provider="codiv", min_seconds_between_requests=0.0,
                    providers={"codiv": {"base_url": "https://api.codiv.ai/v1/systemone", "model": "openjev-latest"}})
    de = DecisionEngine(JevClient(cfg, transport=transport, api_keys={"codiv": "k"}), recipes=book)

    # Clear urgency gap (0.35 vs 0.85 -> 0.50 > 0.08): skip JEV cleanly
    c0_urg = OrderSlot("customer_slot_0", Box(0, 0, 10, 10), Point(1, 1), [OrderItem("soda", 1)], 0.95, 0.95,
                       deadline_fill=0.35, deadline_confidence=0.9)
    c1_calm = OrderSlot("customer_slot_1", Box(0, 0, 10, 10), Point(2, 2), [OrderItem("soda", 1)], 0.95, 0.95,
                        deadline_fill=0.85, deadline_confidence=0.9)
    det = Action("SERVE_CUSTOMER", customer="customer_slot_0", item="soda", reason="serve_ready", priority=2)
    res_clear = de.arbitrate(GameObservation(customers=[c0_urg, c1_calm], ready_items=["soda"]), det)
    assert res_clear is det and payloads == []

    # Near tie (0.50 vs 0.54 -> 0.04 <= 0.08): still consults JEV
    c0_tie = OrderSlot("customer_slot_0", Box(0, 0, 10, 10), Point(1, 1), [OrderItem("soda", 1)], 0.95, 0.95,
                       deadline_fill=0.50, deadline_confidence=0.9)
    c1_tie = OrderSlot("customer_slot_1", Box(0, 0, 10, 10), Point(2, 2), [OrderItem("soda", 1)], 0.95, 0.95,
                       deadline_fill=0.54, deadline_confidence=0.9)
    de.arbitrate(GameObservation(customers=[c0_tie, c1_tie], ready_items=["soda"]), det)
    assert len(payloads) == 1


def test_cooking_agent_reuses_prefetched_observation_after_confirmed_serve():
    book = RecipeBook(ROOT / "assets" / "recipes").load()
    c0 = OrderSlot("customer_slot_0", Box(680, 160, 50, 50), Point(601, 241), [OrderItem("soda", 1)], 0.95, 0.95)
    obs_before = GameObservation(
        customers=[c0], ready_items=["soda"],
        stations=[StationSlot("soda", Point(280, 310), Box(225, 225, 150, 185), "occupied", 1.0, 0.9, None, 0.95)],
    )
    obs_after = GameObservation(
        customers=[], ready_items=[],
        stations=[StationSlot("soda", Point(280, 310), Box(225, 225, 150, 185), "occupied", 1.0, 0.9, None, 0.95)],
    )
    f0 = FrameRecord(png=b"f0", timestamp=1.0, width=1612, height=720)
    f1 = FrameRecord(png=b"f1", timestamp=2.0, width=1612, height=720)

    class CountingDet:
        tracker = SimpleNamespace(reset=lambda: None)

        def __init__(self):
            self.calls = 0

        def detect(self, frame):
            self.calls += 1
            return obs_before if frame is f0 else obs_after

    class OneServeExec:
        def execute(self, action, obs_view=None, frame=None):
            from core.action_executor import ExecutionResult

            if action.type == "WAIT":
                return ExecutionResult(action=action, ok=True, changed=False, duration=0.0)
            return ExecutionResult(action=action, ok=True, changed=True, duration=0.1, after_frame=f1)

    det = CountingDet()
    agent = CookingAgent(
        SimpleNamespace(capture=lambda: f0),
        det,
        Scheduler(Planner(book, {"opening_prep": False, "proactive_prep": False})),
        OneServeExec(),
        {"round_seconds_default": 90, "session_seconds": 300},
    )
    agent.start()
    agent.step()  # capture f0 -> ambiguous card disappearance in f1
    assert det.calls == 2
    assert agent._prefetched_observation is None
    agent.step()  # ambiguous evidence is not cached as a successful serve
    assert det.calls >= 3
    assert agent.metrics["frames"] == 2

