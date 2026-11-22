from dataclasses import dataclass


@dataclass(frozen=True)
class CardDelta:
    customer: str
    before_items: tuple[tuple[str, int], ...]
    after_items: tuple[tuple[str, int], ...]
    card_gone: bool
    screen_confidence: float

    def consumed(self) -> dict[str, int]:
        before, after = dict(self.before_items), dict(self.after_items)
        return {food: before[food] - after.get(food, 0)
                for food in sorted(before) if before[food] > after.get(food, 0)}


def _items(card) -> tuple[tuple[str, int], ...]:
    totals: dict[str, int] = {}
    for item in card.items:
        totals[item.food] = totals.get(item.food, 0) + item.outstanding
    return tuple(sorted(totals.items()))


def diff_cards(before: list, after: list, min_confidence: float = 0.7) -> list[CardDelta]:
    current = {card.id: card for card in after}
    deltas = []
    for card in sorted(before, key=lambda c: c.id):
        if card.order_confidence < min_confidence:
            continue
        old_items = _items(card)
        other = current.get(card.id)
        if other is None:
            deltas.append(CardDelta(card.id, old_items, (), True, card.order_confidence))
            continue
        confidence = min(card.order_confidence, other.order_confidence)
        if confidence >= min_confidence:
            deltas.append(CardDelta(card.id, old_items, _items(other), False, confidence))
    return deltas


def verify_serve(action_customer: str, action_item: str | None, deltas: list[CardDelta],
                 min_confidence: float = 0.7) -> tuple[bool, str]:
    delta = next((d for d in deltas if d.customer == action_customer), None)
    if delta is None:
        return False, f"no card delta for {action_customer}"
    if delta.screen_confidence < min_confidence:
        return False, f"{action_customer} card confidence below threshold"
    if delta.card_gone:
        return True, f"{action_customer} card disappeared"
    consumed = delta.consumed()
    if action_item is not None and consumed.get(action_item, 0) >= 1:
        return True, f"{action_customer} {action_item} count decreased"
    if action_item is None and consumed:
        return True, f"{action_customer} order count decreased"
    return False, f"{action_customer} card has no matching item decrease"


__all__ = ["CardDelta", "diff_cards", "verify_serve"]
