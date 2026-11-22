from types import SimpleNamespace
from pathlib import Path

import numpy as np

from core.entry_gate import EntryGate
from core.screen_capture import encode_png
from core.ticket_guard import TicketReading
from core.types import Box, Detection, FrameRecord, Point


class FakeController:
    def __init__(self):
        self.taps = []

    def tap(self, x, y):
        self.taps.append((x, y))


class FakeCapture:
    def __init__(self, frame):
        self.frame = frame

    def capture(self):
        return self.frame


class FakeEngine:
    def __init__(self, hit):
        template = SimpleNamespace(path=Path(__file__))
        self.library = SimpleNamespace(templates={"button:mulai": template})
        self.hit = hit

    def detect(self, image, name):
        return [] if self.hit is None else [self.hit]


def make_frame(width=200, height=100):
    png = encode_png(np.zeros((max(1, height), max(1, width), 3), dtype=np.uint8))
    return FrameRecord(png=png, timestamp=0.0, width=width, height=height)


def make_detection(point):
    return Detection(kind="ui", label="button:mulai", confidence=0.99,
                     box=Box(point.x - 10, point.y - 10, 20, 20), point=point)


def make_gate(frame, hit, safe_region, controller, forbidden_check=None, ticket_reader=None):
    gate = EntryGate(
        FakeEngine(hit), controller, FakeCapture(frame),
        config={"entry_templates": ["button:mulai"],
                "entry_safe_region": safe_region,
                "entry_calibration_size": (200, 100),
                "forbidden_check": forbidden_check,
                "entry_post_tap_wait": 0.0},
        ticket_reader=ticket_reader,
    )
    return gate


def test_entry_tap_point_outside_screen_is_rejected():
    controller = FakeController()
    gate = make_gate(make_frame(), make_detection(Point(220, 60)), Box(100, 50, 80, 40),
                     controller, ticket_reader=lambda: TicketReading(1, 0.9))
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "outside screen" in result.detail
    assert controller.taps == []


def test_entry_tap_rejects_invalid_frame_dimensions():
    controller = FakeController()
    gate = make_gate(make_frame(0, 100), make_detection(Point(120, 60)), Box(100, 50, 80, 40),
                     controller, ticket_reader=lambda: TicketReading(1, 0.9))
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "invalid frame dimensions" in result.detail
    assert controller.taps == []


def test_empty_forbidden_list_does_not_allow_point_outside_entry_region():
    controller = FakeController()
    gate = make_gate(make_frame(), make_detection(Point(30, 60)), Box(100, 50, 80, 40),
                     controller, forbidden_check=lambda *args: False,
                     ticket_reader=lambda: TicketReading(1, 0.9))
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "calibrated button region" in result.detail
    assert controller.taps == []


def test_no_entry_visible_without_gameplay_evidence_blocks_live_action():
    from core.cooking_scheduler import Action
    from core.order_detector import GameObservation
    from core.state_machine import CookingAgent, State

    class Detector:
        def detect(self, frame):
            return GameObservation(customers=[], stations=[])

    class Gate:
        def enter(self, dry_run=False):
            return SimpleNamespace(status="no_entry_visible", as_dict=lambda: {})

    class Executor:
        def __init__(self):
            self.calls = []

        def execute(self, *args, **kwargs):
            self.calls.append(args)
            raise AssertionError("must not execute without gameplay evidence")

    class Scheduler:
        def decide(self, *args, **kwargs):
            return Action("START_COOKING", station="grill", item="burger")

    executor = Executor()
    agent = CookingAgent(FakeCapture(make_frame()), Detector(), Scheduler(), executor,
                         {"dry_run": False}, entry_gate=Gate())
    agent.start()
    result = agent.step()
    assert result.action is None
    assert executor.calls == []
    assert agent.entry_status == "pending"
    assert result.state == State.OBSERVE


def test_positive_gameplay_evidence_allows_no_entry_screen_classification():
    from core.order_detector import GameObservation, StationSlot
    from core.state_machine import CookingAgent

    station = StationSlot(id="grill", open_point=Point(20, 20), box=Box(10, 10, 20, 20),
                          state="idle", progress=0.0, progress_confidence=0.9,
                          product=None, confidence=0.99)
    observation = GameObservation(customers=[], stations=[station])
    assert CookingAgent._has_positive_gameplay_evidence(observation)
