"""Latency instrumentation on the real tick path.

The recorder must measure the stages it claims to measure and must never change
behaviour when it is absent. Both halves matter: an instrumentation layer that
alters the loop is a regression, and one that silently records nothing is a lie
in the benchmark report.
"""

from __future__ import annotations

from core.cooking_scheduler import Action, Planner, Scheduler
from core.latency import LatencyRecorder
from core.recipe_engine import RecipeBook
from core.state_machine import CookingAgent, State
from core.types import Box, Point
from core.order_detector import GameObservation, OrderItem, OrderSlot


class Frame:
    width = 100
    height = 100

    def __init__(self, meta=None):
        self.png = b"frame"
        self.timestamp = 1.0
        self.meta = meta or {}


class Capture:
    def __init__(self, meta=None):
        self.calls = 0
        self.meta = meta or {}

    def capture(self):
        self.calls += 1
        return Frame(self.meta)


class Detector:
    def __init__(self, observation):
        self.observation = observation
        self.calls = 0
        self.tracker = type("T", (), {"reset": lambda self: None})()

    def detect(self, frame=None, img=None):
        self.calls += 1
        return self.observation


class Executor:
    def __init__(self):
        self.calls = 0

    def execute(self, action, obs_view=None, frame=None):
        self.calls += 1
        from core.action_executor import ExecutionResult

        return ExecutionResult(action=action, ok=True, changed=True, duration=0.0)


def _observation() -> GameObservation:
    return GameObservation(
        customers=[OrderSlot(id="c1", order_box=Box(0, 0, 60, 120),
                             tap_point=Point(30, 60),
                             items=[OrderItem(food="burger", quantity=1)],
                             confidence=0.9, order_confidence=0.9)],
        stations=[],
    )


def _agent(recorder=None, capture_meta=None):
    recipes = RecipeBook(None)
    scheduler = Scheduler(Planner(recipes))
    detector = Detector(_observation())
    capture = Capture(capture_meta)
    executor = Executor()
    agent = CookingAgent(capture, detector, scheduler, executor,
                         {"round_seconds_default": 0, "session_seconds": 0,
                          "dry_run": True},
                         recorder=recorder)
    return agent, capture, detector, executor


def test_recorder_is_optional_and_the_tick_behaves_identically():
    """Without a recorder the loop must be unchanged (no new attributes required)."""
    agent, capture, detector, executor = _agent(recorder=None)
    agent.start()
    agent.step()
    assert capture.calls == 1
    assert detector.calls == 1
    assert "latency" not in agent.summary()


def test_tick_records_capture_and_vision_stages():
    recorder = LatencyRecorder()
    agent, *_ = _agent(recorder=recorder)
    agent.start()
    agent.step()

    stages = recorder.report()["stages_ms"]
    assert "capture" in stages and stages["capture"]["count"] == 1
    assert "vision" in stages and stages["vision"]["count"] == 1
    assert stages["capture"]["p50"] >= 0.0


def test_tick_counts_frames_and_dropped_frames_from_frame_metadata():
    recorder = LatencyRecorder()
    agent, *_ = _agent(recorder=recorder,
                       capture_meta={"frame_age": 0.05, "dropped_frames": 3})
    agent.start()
    agent.step()

    report = recorder.report()
    assert report["counters"]["frames_captured"] == 1
    assert report["counters"]["dropped_frames"] == 3
    # frame_age is host residence time and is recorded as such (in ms).
    assert report["stages_ms"]["frame_age"]["p50"] == 50.0


def test_summary_exposes_latency_and_separate_rates():
    recorder = LatencyRecorder()
    agent, *_ = _agent(recorder=recorder)
    agent.start()
    agent.step()

    summary = agent.summary()
    assert "latency" in summary and "rates" in summary
    rates = summary["rates"]
    # Four distinct throughput numbers; "capture fps" is not "decision fps".
    for key in ("capture_fps", "decode_fps", "vision_fps", "decision_fps", "action_fps"):
        assert key in rates
    assert set(rates) != {"fps"}, "a single fps number would hide the distinction"


def test_every_dispatched_action_has_a_decision_and_a_command_count():
    """`decisions` counts every tick that produced an action (WAIT included, since
    "do not act" is a decision); `commands` counts only real gestures."""
    recorder = LatencyRecorder()
    recipes = RecipeBook(None)
    scheduler = Scheduler(Planner(recipes))
    detector = Detector(_observation())
    agent = CookingAgent(Capture(), detector, scheduler, Executor(),
                         {"round_seconds_default": 0, "session_seconds": 0},
                         recorder=recorder)
    agent.start()
    result = agent.step()

    report = recorder.report()
    stages = report["stages_ms"]
    counters = report["counters"]
    assert "plan" in stages, "planning always runs"
    assert counters["decisions"] == 1
    if result.action is None or result.action.type in {"WAIT", "REOBSERVE"}:
        assert "commands" not in counters
        assert "dispatch" not in stages, "a WAIT has nothing to dispatch"
    else:
        assert counters["commands"] == 1
        assert stages["dispatch"]["count"] == 1


def test_prefetched_frames_are_counted_separately_from_captured_ones():
    """The serve path reuses the post-action frame; that is not a second capture."""
    recorder = LatencyRecorder()
    agent, capture, detector, executor = _agent(recorder=recorder)
    agent._prefetched_frame = Frame()
    agent.start()
    agent.step()

    counters = recorder.report()["counters"]
    assert counters["prefetched_frames"] == 1
    assert "frames_captured" not in counters
    assert capture.calls == 0, "a prefetched frame must not trigger a capture"
