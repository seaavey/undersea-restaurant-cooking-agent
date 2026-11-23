from dataclasses import dataclass

from core.action_verification import CardDelta, diff_cards, verify_serve


@dataclass
class Item:
    food: str
    outstanding: int


@dataclass
class Card:
    id: str
    items: list
    order_confidence: float = 0.9


def card(cid, **foods):
    return Card(cid, [Item(food, count) for food, count in foods.items()])


def test_consumption_counts_decrease_but_not_unchanged():
    delta = diff_cards([card("a", burger=2)], [card("a", burger=1)])[0]
    assert delta.consumed() == {"burger": 1}
    assert verify_serve("a", "burger", [delta])[0]
    unchanged = diff_cards([card("a", burger=2)], [card("a", burger=2)])[0]
    assert not verify_serve("a", "burger", [unchanged])[0]


def test_unrelated_food_and_other_customer_do_not_verify():
    delta = diff_cards([card("a", burger=1, soda=1)], [card("a", burger=1, soda=0)])[0]
    assert not verify_serve("a", "burger", [delta])[0]
    assert not verify_serve("b", "soda", [delta])[0]


def test_disappearance_and_confidence_floor():
    gone = diff_cards([card("a", burger=1)], [])[0]
    ok, reason = verify_serve("a", "burger", [gone])
    assert not ok
    assert "ambiguous" in reason
    weak = CardDelta("a", (("burger", 2),), (("burger", 1),), False, 0.69)
    assert not verify_serve("a", "burger", [weak])[0]


def test_arrivals_ignored_and_deterministic_ordering():
    before = [card("z", burger=2), card("a", soda=2)]
    after = [card("new", burger=1), card("z", burger=1), card("a", soda=1)]
    first = diff_cards(before, after)
    assert [d.customer for d in first] == ["a", "z"]
    assert first == diff_cards(before, after)
    assert diff_cards([], []) == []
    assert diff_cards([], [card("new", soda=1)]) == []
    assert not verify_serve("a", "soda", [])[0]
