"""A card asking for the same dish several times must count all of them.

Field report (reference Android device, 2026-11-23): a customer card showed FOUR burger icons
and the agent served one. Two places inside `OrderDetector.detect()` dropped the
duplicates - the group loop that skipped a dish already present, and the
`OrderSlot` construction that built one item per detection with no quantity.

These tests drive the real slot-building path, so they fail if either regression
returns. The counting is NOT reimplemented here: `_slot_orders` supplies the
foods and `aggregate_foods` is the same helper `detect()` uses to build items.
"""

from __future__ import annotations

from core.order_detector import OrderDetector, aggregate_foods, _dedupe_same_food
from core.types import Box, Detection, Point
from tests import synthetic

CARD = Box(100, 100, 120, 300)
FAR_CARD = Box(1400, 100, 120, 300)


def _icon(food: str, x: int, y: int, w: int = 40, h: int = 40, conf: float = 0.95) -> Detection:
    return Detection(kind="template", label=f"order:{food}", confidence=conf,
                     box=Box(x, y, w, h), point=Point(x + w // 2, y + h // 2))


def _detector() -> OrderDetector:
    return OrderDetector(engine=None, profile=synthetic.profile())


def _items(det: OrderDetector, card: Box, icons: list[Detection]) -> dict[str, int]:
    """Run the production path for one card and return dish -> quantity."""
    foods, _, _, _ = det._slot_orders(card, icons)
    return {item.food: item.quantity for item in aggregate_foods(foods)}


def test_four_burger_icons_on_one_card_become_quantity_four():
    """The reported bug: four burgers were served as one."""
    det = _detector()
    icons = [_icon("burger", 115, 140 + i * 60) for i in range(4)]
    foods, _, _, taken = det._slot_orders(CARD, icons)
    assert len(taken) == 4, "all four icons must be claimed, none dropped"
    assert foods.count("burger") == 4, "the slot must carry four burgers, not one"
    assert _items(det, CARD, icons) == {"burger": 4}


def test_mixed_card_counts_each_dish_separately():
    """burger x2 + soda x1 must stay two items with the right quantities."""
    det = _detector()
    icons = [_icon("burger", 115, 140), _icon("burger", 115, 200),
             _icon("soda", 165, 140)]
    assert _items(det, CARD, icons) == {"burger": 2, "soda": 1}


def test_serve_path_asks_for_all_four():
    """A quantity-4 item must expose four outstanding servings, not one."""
    det = _detector()
    icons = [_icon("burger", 115, 140 + i * 60) for i in range(4)]
    items = aggregate_foods(det._slot_orders(CARD, icons)[0])
    assert len(items) == 1
    assert items[0].quantity == 4
    assert items[0].outstanding == 4


def test_same_dish_on_two_cards_stays_two_customers():
    """Unchanged rule: identical dishes on adjacent cards are separate orders."""
    kept = _dedupe_same_food([_icon("burger", 934, 133, 54, 47),
                              _icon("burger", 1150, 133, 54, 47)])
    assert len(kept) == 2

    det = _detector()
    icons = [_icon("burger", 140, 160, 54, 47)]
    left_foods, _, _, taken = det._slot_orders(CARD, icons)
    right_foods, _, _, _ = det._slot_orders(FAR_CARD, icons, used=set(taken))
    assert left_foods == ["burger"]
    assert right_foods == [], "an icon already claimed by the left card is not reused"


def test_duplicate_template_on_one_icon_still_collapses():
    """A harvest duplicate (fries/fries_row2) must still be one icon."""
    kept = _dedupe_same_food([_icon("fries", 200, 200), _icon("fries_row2", 202, 201)])
    assert len(kept) == 1
