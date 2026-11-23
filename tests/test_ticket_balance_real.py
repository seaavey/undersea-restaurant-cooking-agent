"""Real-frame tests for multi-digit top-right HUD ticket balance reading."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from core.ticket_guard import TicketGuard

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "assets" / "fixtures" / "real" / "lobby_01.png"
NAV = ROOT / "logs" / "capture" / "navigator"
REC = ROOT / "logs" / "recordings" / "rec-20261122-124750" / "frames"


def test_hud_ticket_balance_reads_lobby_01_fixture_as_49():
    assert FIXTURE.exists(), f"missing fixture {FIXTURE}"
    img = cv2.imread(str(FIXTURE), cv2.IMREAD_COLOR)
    assert img is not None
    reading = TicketGuard.read_ticket_from_image(img)
    assert reading.known is True
    assert reading.count == 49
    assert reading.confidence >= 0.75
    assert reading.source == "hud_balance"
    assert reading.digit_box is not None


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("logs/recordings/rec-20261122-124750/frames/000037.png", 45),
        ("logs/capture/navigator/play09_state.png", 44),
        ("logs/capture/navigator/play11_after_confirm.png", 43),
    ],
)
def test_hud_ticket_balance_reads_held_out_real_sessions(rel_path: str, expected: int):
    path = ROOT / rel_path
    if not path.exists():
        pytest.skip(f"frame missing: {path}")
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    assert img is not None
    reading = TicketGuard.read_ticket_from_image(img)
    assert reading.known is True
    assert reading.count == expected
    assert reading.confidence >= 0.75
    assert reading.source == "hud_balance"


@pytest.mark.parametrize(
    "rel_path",
    [
        "logs/capture/navigator/t05_close4.png",
        "logs/capture/navigator/t01_after_close.png",
        "logs/capture/navigator/20261122-204811/001_event_menu_OPEN_UNDERSEA.png",
        "logs/recordings/rec-20261122-124750/frames/000020.png",
        "logs/capture/navigator/play10_now.png",
        "logs/capture/navigator/20261122-182815/002_undersea_restaurant_TAP_MULAI.png",
    ],
)
def test_hud_ticket_balance_rejects_non_entry_and_dimmed_invite_screens(rel_path: str):
    path = ROOT / rel_path
    if not path.exists():
        pytest.skip(f"frame missing: {path}")
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    assert img is not None
    reading = TicketGuard.read_ticket_from_image(img)
    assert reading.count is None
    assert reading.known is False


def test_hud_ticket_balance_rejects_portrait_frame():
    portrait = np.zeros((1612, 720, 3), dtype=np.uint8)
    reading = TicketGuard.read_ticket_from_image(portrait)
    assert reading.count is None
    assert reading.known is False


def test_hud_ticket_reader_handles_single_and_zero_digits_synthetically():
    assert FIXTURE.exists(), f"missing fixture {FIXTURE}"
    img = cv2.imread(str(FIXTURE), cv2.IMREAD_COLOR).copy()
    # Clear existing "49" in the ticket slot with local top-bar background color,
    # then paste the "0" glyph (from coins 660 at x=1142,y=26,w=10,h=15) into it.
    bg = img[22, 1384].copy()
    img[20:46, 1384:1440] = bg
    zero_patch = img[24:43, 1140:1154].copy()  # 14x19 around '0'
    img[24:43, 1400:1414] = zero_patch
    reading = TicketGuard.read_ticket_from_image(img)
    assert reading.known is True
    assert reading.count == 0
    assert reading.confidence >= 0.70


def test_hud_ticket_reader_splits_touching_digits_on_glare_bridge():
    assert FIXTURE.exists(), f"missing fixture {FIXTURE}"
    img = cv2.imread(str(FIXTURE), cv2.IMREAD_COLOR).copy()
    # Bridge the 1-2px gap between '4' and '9' at gray=186 (>180 merge, <=195 split).
    img[30:33, 1406:1411] = (186, 186, 186)
    reading = TicketGuard.read_ticket_from_image(img)
    assert reading.known is True
    assert reading.count == 49
    assert reading.confidence >= 0.75

    shot_44 = ROOT / "logs" / "capture" / "navigator" / "20261122-235518" / "004_undersea_restaurant_OPEN_UNDERSEA.png"
    if shot_44.exists():
        img44 = cv2.imread(str(shot_44), cv2.IMREAD_COLOR)
        r44 = TicketGuard.read_ticket_from_image(img44)
        assert r44.known is True
        assert r44.count == 44
        assert r44.confidence >= 0.85
