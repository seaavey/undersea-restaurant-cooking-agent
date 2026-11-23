"""End-to-end order quantity through the real `detect()` path.

Earlier versions of these tests called `_slot_orders` and `aggregate_foods`
directly. That proved the helper worked but not that `detect()` builds the slots
correctly - the aggregation could be unwired from `detect()` and the suite would
still pass. These tests prime the temporal tracker and run the production
`detect()` body, so the regression the field report describes (four burgers on one
card served as one) fails here if it ever returns.

The vision engine is scripted: it answers with fixed detections for the customer
and order regions instead of running template matching. Everything after that
point - dedupe, grouping, slot construction, quantity aggregation - is production
code.

Geometry note: the numbers below are synthetic layout coordinates for a
1612x720 frame, not measured game constants. They exist so the customer/order
regions overlap the way they do on a real card; nothing here asserts a game
coordinate.
"""

from __future__ import annotations

import numpy as np

from core.order_detector import OrderDetector
from core.types import Box, Detection, Point
from tests import synthetic

FRAME_W, FRAME_H = 1612, 720


class _StubLibrary:
    def __init__(self, names: list[str]):
        self._names = list(names)

    def names(self) -> list[str]:
        return list(self._names)


class ScriptedEngine:
    """Returns canned detections by label prefix instead of matching templates."""

    def __init__(self, customers: list[Detection], orders: list[Detection],
                 names: list[str]):
        self._customers = customers
        self._orders = orders
        self._names = names
        self.library = _StubLibrary(names)

    def names(self) -> list[str]:
        return list(self._names)

    def measure_progress(self, img, roi, *args, **kwargs):
        from core.vision_engine import ProgressReading
        return ProgressReading(ratio=0.5, confidence=0.0, method="scripted")

    def measure_progress_station(self, img, roi, *args, **kwargs):
        from core.vision_engine import ProgressReading
        return ProgressReading(ratio=0.0, confidence=0.0, method="scripted")

    def detect_any(self, img, names, region=None, **kwargs):
        wanted = set(names)
        if wanted & {n for n in self._names if n.startswith("customer:")}:
            return list(self._customers)
        if any(n.startswith("order:") for n in wanted):
            return list(self._orders)
        return []


def _card(cx: int, y: int = 140) -> Detection:
    return Detection(kind="template", label="customer:card", confidence=0.95,
                     box=Box(cx, y, 120, 260), point=Point(cx + 60, y + 130))


def _order(food: str, x: int, y: int) -> Detection:
    return Detection(kind="template", label=f"order:{food}", confidence=0.95,
                     box=Box(x, y, 40, 40), point=Point(x + 20, y + 20))


def _detector(customers, orders) -> OrderDetector:
    names = ["customer:card", "order:burger", "order:soda", "order:fries"]
    det = OrderDetector(engine=ScriptedEngine(customers, orders, names),
                        profile=synthetic.profile())
    det.tracker.min_hits = 1          # confirm on the first frame
    det.confidence_threshold = 0.5
    return det


def _frame():
    img = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    return type("F", (), {"png": b"", "bgr": img, "timestamp": 0.0,
                          "width": FRAME_W, "height": FRAME_H})()


def test_four_burgers_on_one_card_reach_detect_as_quantity_four():
    """The reported bug, through detect(): one slot, quantity 4."""
    card = _card(120)
    burgers = [_order("burger", 130, 150 + i * 40) for i in range(4)]
    det = _detector([card], burgers)
    obs = det.detect(_frame())
    assert len(obs.customers) == 1, "one card must stay one customer"
    items = {i.food: i.quantity for i in obs.customers[0].items}
    assert items == {"burger": 4}, f"expected 4 burgers, got {items}"


def test_identical_dishes_on_two_cards_reach_detect_as_two_slots():
    """The neighbouring rule that must NOT change, through detect().

    Two customers, each asking for one burger, must be two orders of one. The
    earlier version of this test reused one detection for both cards, which only
    proved a claimed icon is not reused.
    """
    left, right = _card(120), _card(1290)
    orders = [_order("burger", 130, 150), _order("burger", 1300, 150)]
    det = _detector([left, right], orders)
    obs = det.detect(_frame())
    assert len(obs.customers) == 2, "two cards must stay two customers"
    per_card = [{i.food: i.quantity for i in c.items} for c in obs.customers]
    assert per_card == [{"burger": 1}, {"burger": 1}], per_card


def test_mixed_card_reaches_detect_with_two_counted_items():
    card = _card(120)
    orders = [_order("burger", 130, 150), _order("burger", 130, 195),
              _order("soda", 175, 150)]
    det = _detector([card], orders)
    obs = det.detect(_frame())
    assert len(obs.customers) == 1
    items = {i.food: i.quantity for i in obs.customers[0].items}
    assert items == {"burger": 2, "soda": 1}, items
