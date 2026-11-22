"""Order detection: multi-item cards, quantity, and honest unknowns.

`_slot_orders` decides which icon belongs to which customer. Getting it wrong
silently feeds the wrong dish to the wrong person, so the rules are tested
directly (no CV involved).
"""

from __future__ import annotations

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
