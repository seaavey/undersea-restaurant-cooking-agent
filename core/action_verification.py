from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ServeOutcome(str, Enum):
    """Evidence strength for a serve attempt, independent of gesture dispatch."""

    CONFIRMED_SUCCESS = "confirmed_success"
    PROBABLE_SUCCESS = "probable_success"
    CONFIRMED_FAILURE = "confirmed_failure"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ServeVerification:
    outcome: ServeOutcome
    reason: str
    evidence: str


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


def classify_serve(action_customer: str, action_item: str | None,
                   deltas: list[CardDelta], min_confidence: float = 0.7) -> ServeVerification:
    """Classify observed card evidence conservatively.

    A matching item-count decrease is probable: it shows the ordered item left
    the card but not that the game awarded a point. A disappeared card is
    ambiguous between service and expiration. CardDelta contains no separate
    expiration signal, so EXPIRED/CONFIRMED_FAILURE cannot be inferred here.
    """
    delta = next((d for d in deltas if d.customer == action_customer), None)
    if delta is None:
        return ServeVerification(ServeOutcome.UNKNOWN,
                                f"no card delta for {action_customer}", "none")
    if delta.screen_confidence < min_confidence:
        return ServeVerification(ServeOutcome.UNKNOWN,
                                f"{action_customer} card confidence below threshold",
                                "low_confidence")
    if delta.card_gone:
        return ServeVerification(ServeOutcome.UNKNOWN,
                                f"{action_customer} card disappeared; serve outcome ambiguous",
                                "card_disappeared")
    consumed = delta.consumed()
    if action_item is not None and consumed.get(action_item, 0) >= 1:
        return ServeVerification(ServeOutcome.PROBABLE_SUCCESS,
                                f"{action_customer} {action_item} count decreased",
                                "item_count_decreased")
    if action_item is None and consumed:
        return ServeVerification(ServeOutcome.PROBABLE_SUCCESS,
                                f"{action_customer} order count decreased",
                                "order_count_decreased")
    return ServeVerification(ServeOutcome.UNKNOWN,
                            f"{action_customer} card has no matching item decrease",
                            "unchanged")


def verify_serve(action_customer: str, action_item: str | None,
                 deltas: list[CardDelta], min_confidence: float = 0.7) -> tuple[bool, str]:
    """Backward-compatible bool API; only probable item consumption returns True."""
    result = classify_serve(action_customer, action_item, deltas, min_confidence)
    return result.outcome is ServeOutcome.PROBABLE_SUCCESS, result.reason


__all__ = [
    "CardDelta", "ServeOutcome", "ServeVerification", "diff_cards",
    "classify_serve", "verify_serve",
]
