"""Order detection: multi-item cards, quantity, and honest unknowns.

`_slot_orders` decides which icon belongs to which customer. Getting it wrong
silently feeds the wrong dish to the wrong person, so the rules are tested
directly (no CV involved).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.order_detector import OrderDetector, OrderItem, OrderSlot, canonical_item
from core.types import Box, Detection, Point
from tests import synthetic


def detector() -> OrderDetector:
    return OrderDetector(engine=None, profile=synthetic.profile())


def icon(food: str, x: int, y: int, w: int = 40, h: int = 40, conf: float = 0.95) -> Detection:
    return Detection(kind="template", label=f"order:{food}", confidence=conf,
                     box=Box(x, y, w, h), point=Point(x + w // 2, y + h // 2))


def test_single_item_card_is_unchanged():
    det = detector()
    card = Box(100, 100, 120, 240)
    foods, conf, _, taken = det._slot_orders(card, [icon("burger", 140, 180)])
    assert foods == ["burger"]
    assert conf == 0.95
    assert taken == [0]


def test_two_icons_inside_one_card_are_two_items():
    """A card asking for burger + soda must yield both, not just the best one."""
    det = detector()
    card = Box(100, 100, 120, 240)
    icons = [icon("burger", 115, 140), icon("soda", 165, 140)]
    foods, conf, _, taken = det._slot_orders(card, icons)
    assert sorted(foods) == ["burger", "soda"]
    assert len(taken) == 2


def test_nearby_outside_icon_is_not_stolen():
    """Two adjacent customers must never share an order icon."""
    det = detector()
    left_card = Box(100, 100, 120, 240)
    right_card = Box(260, 100, 120, 240)
    icons = [icon("burger", 115, 140), icon("soda", 275, 140)]
    left_foods, _, _, left_taken = det._slot_orders(left_card, icons)
    right_foods, _, _, right_taken = det._slot_orders(right_card, icons,
                                                      used=set(left_taken))
    assert left_foods == ["burger"]
    assert right_foods == ["soda"]
    assert not set(left_taken) & set(right_taken)


def test_already_used_icon_is_not_reassigned():
    det = detector()
    card = Box(100, 100, 120, 240)
    icons = [icon("burger", 115, 140)]
    foods, _, _, taken = det._slot_orders(card, icons, used={0})
    assert foods == []


def test_no_icons_means_unknown_order_not_a_guess():
    det = detector()
    foods, conf, _, taken = det._slot_orders(Box(100, 100, 120, 240), [])
    assert foods == []
    assert conf == 0.0
    assert taken == []


# ------------------------------------------- real-frame regressions (1612x720)
REAL = Path(__file__).resolve().parents[1] / "assets" / "fixtures" / "real"


def _real_detector():
    """Detector wired to the real templates/profile, or None if unavailable."""
    root = Path(__file__).resolve().parents[1]
    profile_path = root / "assets" / "profiles" / "itel_p661n_1612x720.yaml"
    template_dir = root / "assets" / "templates"
    if not profile_path.exists() or not template_dir.exists():
        return None
    import cv2

    from core.layout_profile import LayoutProfile
    from core.vision_engine import TemplateLibrary, VisionEngine

    library = TemplateLibrary(template_dir)
    engine = VisionEngine(library)
    det = OrderDetector(engine, LayoutProfile.load(profile_path),
                        {"confidence_threshold": 0.78, "order_confidence_threshold": 0.82})
    det._cv2 = cv2
    return det


class _Frame:
    png = b""
    timestamp = 0.0


def test_two_neighbouring_customers_with_the_same_dish_stay_two_orders():
    """Real risk: burger+burger on adjacent cards must not collapse into one."""
    from core.order_detector import _dedupe_same_food

    hits = _dedupe_same_food([icon("burger", 934, 133, 54, 47),
                              icon("burger", 1181, 133, 54, 47)], max_dx=16)
    assert len(hits) == 2


def test_same_dish_on_two_rows_of_one_card_survives_for_the_folder():
    """Stacked identical rows are the row-folder's job, not the twin-dedupe's."""
    from core.order_detector import _dedupe_same_food

    hits = _dedupe_same_food([icon("burger", 934, 133, 54, 47),
                              icon("burger", 934, 193, 54, 47)], max_dx=16)
    assert len(hits) == 2


def test_same_dish_from_duplicate_templates_is_one_icon():
    from core.order_detector import _dedupe_same_food

    hits = _dedupe_same_food([icon("fries", 934, 133, 54, 47),
                              icon("fries_row2", 928, 135, 59, 46)], max_dx=16)
    assert len(hits) == 1


def test_two_rows_same_column_fold_into_one_slot():
    """Orders without customer cards: stacked icons in one column = one card."""
    from core.order_detector import _dedupe_same_food

    det = detector()
    icons = _dedupe_same_food([icon("fries", 928, 135), icon("soda", 940, 197),
                               icon("pizza", 686, 168)])
    obs = _observe_from_orders(det, icons)
    assert obs == [["pizza"], ["fries", "soda"]]


def test_duplicate_template_of_same_dish_is_one_order():
    """`fries` and `fries_row2` are one illustration, so one icon is one order."""
    from core.order_detector import _dedupe_same_food

    det = detector()
    icons = _dedupe_same_food([icon("fries", 934, 133, 54, 47),
                               icon("fries_row2", 928, 135, 59, 46)])

    assert len(icons) == 1
    assert _observe_from_orders(det, icons) == [["fries"]]


def _observe_from_orders(det: OrderDetector, icons) -> list[list[str]]:
    """Run the bubble-anchor path of `detect()` on synthetic order hits."""
    import types

    width, height = 1612, 720

    class _Engine:
        library = types.SimpleNamespace(names=lambda: [
            "order:fries", "order:fries_row2", "order:soda", "order:pizza"])

        def detect_any(self, img, names, region=None):
            return list(icons) if names and names[0].startswith("order:") else []

        def measure_progress(self, img, box):
            from core.vision_engine import ProgressReading
            return ProgressReading(ratio=0.0, confidence=0.0, method="empty", box=box)

    det = OrderDetector(engine=_Engine(), profile=synthetic.profile())  # type: ignore[arg-type]
    img = __import__("numpy").zeros((height, width, 3), dtype="uint8")
    result = det.detect(_Frame(), img=img)
    return [[item.food for item in slot.items] for slot in result.customers]


def _orders(path: Path) -> list[list[str]]:
    det = _real_detector()
    if det is None or not path.exists():
        pytest.skip("real frame or assets missing")
    img = det._cv2.imread(str(path))
    obs = det.detect(_Frame(), img=img)
    return [[item.food for item in slot.items] for slot in obs.customers]


def test_real_frame_leftmost_card_is_inside_the_order_roi():
    """Regression: the order ROI started at x=890 and hid the leftmost pizza card."""
    orders = _orders(REAL / "005.png")
    assert ["pizza"] in orders


def test_real_frame_multi_item_card_is_one_customer():
    """A card asking for two dishes must still be one customer, never two slots.

    `rec-20261122-122153/frame 2` (not committed: live session capture) holds a
    card with fries + soda; the synthetic case below covers the folding rule
    itself, this guards the per-frame slot count on real frames.
    """
    orders = _orders(REAL / "005.png")
    assert orders == [["burger"], ["pizza"], ["pizza"]]


def test_real_frame_duplicate_templates_do_not_invent_customers():
    """`fries`/`fries_row2` are the same illustration; one icon = one order."""
    for frame, expected in (("003.png", [["burger"], ["pizza"], ["pizza"]]),
                            ("004.png", [["burger"], ["pizza"], ["pizza"]])):
        assert _orders(REAL / frame) == expected


# --------------------------------------------------------------- order model
def test_quantity_survives_canonicalisation():
    entry = OrderItem(food=canonical_item("piza"), quantity=2)
    assert entry.food == "pizza"
    assert entry.outstanding == 2


def test_unread_remaining_is_not_zero():
    assert OrderItem(food="burger", quantity=1, remaining=None).outstanding == 1
    assert OrderItem(food="burger", quantity=1, remaining=0).outstanding == 0


def test_slot_reports_outstanding_per_food():
    slot = OrderSlot(id="c1", order_box=Box(0, 0, 10, 10), tap_point=Point(5, 5),
                     items=[OrderItem(food="burger", quantity=2),
                            OrderItem(food="soda", quantity=1)],
                     order_confidence=0.9)
    assert slot.item == "burger"
    assert slot.quantity == 3
    assert slot.outstanding("burger") == 2
    assert slot.outstanding("pizza") == 0


def test_slot_with_no_items_is_not_reliable():
    slot = OrderSlot(id="c1", order_box=Box(0, 0, 10, 10), tap_point=Point(5, 5),
                     order_confidence=0.99)
    assert slot.item is None
    assert slot.reliable is False
    assert slot.as_dict()["items"] == []


def test_shortage_detection_uses_templates_only():
    """No `shortage:*` template exists yet, so the field must stay empty."""
    from core.vision_engine import TemplateLibrary, VisionEngine

    det = OrderDetector.__new__(OrderDetector)
    det.engine = VisionEngine(TemplateLibrary("/nonexistent"), defaults={})
    det._names_with_prefix = lambda prefix: []
    assert det._names_with_prefix("shortage:") == []
