"""Entry-gate tests against the real lobby screenshot from the phone.

The recording used here (assets/fixtures/real) is untouched device output:
`lobby_01.png` is a 1612x720 frame of the event lobby with the yellow "Mulai"
button, `button_mulai.png` is the harvested template, and a synthetic
"minigame" frame simulates the screen after starting.

The controller is a fake, so no tap ever leaves the machine.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from core.entry_gate import EntryGate
from core.screen_capture import diff_score, image_size
from core.ticket_guard import TicketReading
from core.types import FrameRecord
from core.vision_engine import TemplateLibrary, VisionEngine

FIXTURES = Path(__file__).resolve().parents[1] / "assets" / "fixtures" / "real"


class FakeController:
    def __init__(self):
        self.taps: list[tuple[int, int]] = []

    def tap(self, x, y, duration_ms=40):
        self.taps.append((int(x), int(y)))
        return None


class FakeCapture:
    """Returns queued frames; repeats the last one when exhausted."""

    def __init__(self, frames: list[bytes]):
        self.frames = list(frames)
        self.index = 0

    def capture(self) -> FrameRecord:
        idx = min(self.index, len(self.frames) - 1)
        self.index += 1
        png = self.frames[idx]
        w, h = image_size(png)
        return FrameRecord(png=png, timestamp=0.0, width=w, height=h, source="fixture")


@pytest.fixture(scope="module")
def real_templates() -> Path:
    if not (FIXTURES / "button_mulai.png").exists():
        pytest.skip("real fixtures missing")
    return FIXTURES


def _library(tmp: Path) -> TemplateLibrary:
    root = tmp / "templates"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURES / "button_mulai.png", root / "button_mulai.png")
    shutil.copy(FIXTURES / "button_mulai.json", root / "button_mulai.json")
    return TemplateLibrary(root, defaults={"use_grayscale": True, "confidence_threshold": 0.85})


def test_real_lobby_frame_shape():
    png = (FIXTURES / "lobby_01.png").read_bytes()
    assert image_size(png) == (1612, 720)


def test_real_template_matches_lobby_and_not_gameplay(tmp_path):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    inside = (FIXTURES / "minigame_sim.png").read_bytes()
    hits = eng.detect(_decode(lobby), "button:mulai")
    assert hits and hits[0].confidence >= 0.85
    assert eng.detect(_decode(inside), "button:mulai") == []


def test_entry_gate_taps_mulai_and_confirms(tmp_path):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    inside = (FIXTURES / "minigame_sim.png").read_bytes()
    ctrl = FakeController()
    cap = FakeCapture([lobby, inside])
    gate = EntryGate(eng, ctrl, cap, config={"entry_post_tap_wait": 0.0},
                     ticket_reader=lambda: TicketReading(1, 0.9, round_cost=1))
    result = gate.enter()
    assert result.status == "entry_confirmed"
    assert result.tapped
    assert len(ctrl.taps) == 1
    x, y = ctrl.taps[0]
    # the tap must be inside the real button box (1257,602,276,92)
    assert 1257 <= x <= 1533 and 602 <= y <= 694


def test_entry_gate_dry_run_never_taps(tmp_path):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    ctrl = FakeController()
    gate = EntryGate(eng, ctrl, FakeCapture([lobby]), config={"entry_post_tap_wait": 0.0},
                     ticket_reader=lambda: (_ for _ in ()).throw(AssertionError("dry-run must not read tickets")))
    result = gate.enter(dry_run=True)
    assert result.status == "entry_confirmed" and not result.tapped
    assert ctrl.taps == []


def test_entry_gate_refuses_missing_ticket_precheck(tmp_path):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    ctrl = FakeController()
    gate = EntryGate(eng, ctrl, FakeCapture([lobby]), config={"entry_post_tap_wait": 0.0})
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "precheck unavailable" in result.detail
    assert ctrl.taps == []


@pytest.mark.parametrize("reading", [TicketReading(None, 0.0), TicketReading(0, 0.9), None])
def test_entry_gate_refuses_unknown_or_zero_ticket(tmp_path, reading):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    ctrl = FakeController()
    gate = EntryGate(eng, ctrl, FakeCapture([lobby]),
                     config={"entry_post_tap_wait": 0.0},
                     ticket_reader=lambda: reading)
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "unknown or zero" in result.detail
    assert ctrl.taps == []


def test_entry_gate_refuses_when_round_cost_is_unknown(tmp_path):
    """A balance with no price cannot prove a round is affordable."""
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    ctrl = FakeController()
    gate = EntryGate(eng, ctrl, FakeCapture([lobby]),
                     config={"entry_post_tap_wait": 0.0},
                     ticket_reader=lambda: TicketReading(43, 0.9, round_cost=None))
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "round cost unknown" in result.detail
    assert ctrl.taps == []


def test_entry_gate_refuses_when_balance_is_below_round_cost(tmp_path):
    """The reported trap: a price must never be compared against itself."""
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    ctrl = FakeController()
    gate = EntryGate(eng, ctrl, FakeCapture([lobby]),
                     config={"entry_post_tap_wait": 0.0},
                     ticket_reader=lambda: TicketReading(1, 0.9, round_cost=5))
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "below round cost" in result.detail
    assert ctrl.taps == []


def test_entry_gate_refuses_ticket_read_error(tmp_path):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    ctrl = FakeController()
    def fail_read():
        raise RuntimeError("read failed")
    gate = EntryGate(eng, ctrl, FakeCapture([lobby]),
                     config={"entry_post_tap_wait": 0.0}, ticket_reader=fail_read)
    result = gate.enter()
    assert result.status == "entry_failed"
    assert "ticket precheck failed" in result.detail
    assert ctrl.taps == []


def test_entry_gate_reports_when_no_button(tmp_path):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    inside = (FIXTURES / "minigame_sim.png").read_bytes()
    ctrl = FakeController()
    gate = EntryGate(eng, ctrl, FakeCapture([inside]), config={"entry_post_tap_wait": 0.0})
    result = gate.enter()
    assert result.status == "no_entry_visible"
    assert ctrl.taps == []


def test_entry_gate_respects_forbidden_region(tmp_path):
    eng = VisionEngine(_library(tmp_path), defaults={"use_grayscale": True})
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    ctrl = FakeController()
    gate = EntryGate(eng, ctrl, FakeCapture([lobby]),
                     config={"entry_post_tap_wait": 0.0,
                             "forbidden_check": lambda x, y, w, h: True})
    result = gate.enter()
    assert result.status == "entry_failed"
    assert ctrl.taps == []


def test_entry_tap_changes_screen_measurably():
    lobby = (FIXTURES / "lobby_01.png").read_bytes()
    inside = (FIXTURES / "minigame_sim.png").read_bytes()
    assert diff_score(lobby, inside) > 2.0


def _decode(png: bytes):
    from core.screen_capture import decode_png

    return decode_png(png)