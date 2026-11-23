"""Regression tests against REAL device frames.

Fixtures (untouched `adb exec-out screencap` output, 1612x720 landscape):
    lobby_01.png        event lobby with the yellow "Mulai" button
    button_mulai.png    template harvested from that lobby
    003..006.png        four consecutive gameplay frames, 3 s apart, with two
                        visible order cards (both pizza) and a green deadline
                        meter draining on the right card

What these tests lock in:
    * menu food icons (harvested from the user's menu screenshots) match the
      order icons drawn inside real order cards;
    * the right card's vertical meter drains monotonically 0.95 -> 0.25, i.e.
      it is the customer's deadline and can drive urgency.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.card_meter import read_vertical_meter
from core.screen_capture import decode_png
from core.types import Box
from core.vision_engine import TemplateLibrary, VisionEngine

FIXTURES = Path(__file__).resolve().parents[1] / "assets" / "fixtures" / "real"
MENU = Path(__file__).resolve().parents[1] / "assets" / "templates"

# meter geometry measured from 4x/14x zooms of frame 006
METER_BOXES = {"left": Box(921, 110, 11, 169), "right": Box(1162, 110, 11, 169)}
GREEN_BGR = (30, 208, 79)

needs_real = pytest.mark.skipif(not (FIXTURES / "006.png").exists(),
                                reason="real gameplay frames not captured")


@pytest.fixture(scope="module")
def engine() -> VisionEngine:
    if not MENU.exists():
        pytest.skip("menu templates missing")
    lib = TemplateLibrary(MENU, defaults={"use_grayscale": False, "confidence_threshold": 0.5})
    return VisionEngine(lib, defaults={"use_grayscale": False})


def _frame(name: str):
    return decode_png((FIXTURES / name).read_bytes())


@needs_real
def test_menu_icons_present_and_tagged(engine):
    names = set(engine.library.names())
    for expected in {"order:burger", "order:soda", "order:pizza", "order:icecream", "order:fries"}:
        assert expected in names, f"{expected} missing from harvested menu templates"


@needs_real
def test_menu_icon_matches_inside_real_order_cards(engine):
    img = _frame("006.png")
    card1 = Box(900, 80, 110, 230)
    card2 = Box(1150, 95, 100, 215)
    hits1 = engine.detect(img, "order:pizza", region=card1)
    hits2 = engine.detect(img, "order:pizza", region=card2)
    assert hits1 and hits1[0].confidence >= 0.8, hits1
    assert hits2 and hits2[0].confidence >= 0.8, hits2
    # the two cards sit side by side, so the two hits must be distinct
    assert abs(hits1[0].box.center.x - hits2[0].box.center.x) > 100
    # and no other menu item may outscore pizza in these cards
    for other in ("order:burger", "order:soda", "order:icecream", "order:fries"):
        for hit in engine.detect(img, other, region=card1) + engine.detect(img, other, region=card2):
            assert hit.confidence < hits1[0].confidence, f"{other} beat pizza: {hit}"


@needs_real
def test_right_card_meter_drains_over_time():
    fills = []
    for name in ("003.png", "004.png", "005.png", "006.png"):
        img = _frame(name)
        reading = read_vertical_meter(img, METER_BOXES["right"], fill_bgr=GREEN_BGR,
                                     tolerance=170, min_saturation=100)
        assert reading.confidence >= 0.5, (name, reading.as_dict())
        fills.append(reading.fill)
    assert fills == sorted(fills, reverse=True), f"meter not monotonic: {fills}"
    assert fills[0] > 0.8 and fills[-1] < 0.4, fills
    # roughly even draining between 3 s samples
    steps = [round(a - b, 2) for a, b in zip(fills, fills[1:])]
    assert all(0.15 < s < 0.40 for s in steps), steps


@needs_real
def test_meter_reading_is_not_triggered_by_card_frame(engine):
    """The card's own red-orange border must not read as meter fill."""
    img = _frame("006.png")
    border_only = Box(900, 85, 10, 200)          # card frame, no meter inside
    reading = read_vertical_meter(img, border_only, fill_bgr=GREEN_BGR,
                                  tolerance=170, min_saturation=100)
    assert reading.confidence < 0.5 or reading.fill < 0.2, reading.as_dict()


@needs_real
def test_lobby_frame_has_no_order_icons(engine):
    """The lobby has menu art too — but not inside a card-sized region at the
    gameplay card coordinates, so the detector must stay quiet there."""
    img = _frame("lobby_01.png")
    assert engine.detect(img, "order:pizza", region=Box(900, 80, 110, 230)) == []
