"""The Mulai button's round cost is the authority on affordability.

Real finding (reference Android device, 2026-11-23): on the Undersea entry page the top-right
HUD balance read 43 while the digit drawn on the Mulai button read 1. The HUD is
*not* the ticket count, so a gate that trusts it can authorise a tap against a
number that has nothing to do with the round. These tests pin the button reader:
it must read the digit, and it must fail closed everywhere else.

The frames are synthesised to match the measured geometry of that screen, so the
tests are portable in CI. They verify the reader's behaviour on synthetic pixels;
they do not re-read the live capture. The live numbers (HUD 43, button 1) are
quoted as the observation that motivated the geometry, not as an assertion.
"""

from __future__ import annotations

import cv2
import numpy as np

from core.ticket_guard import COST_DIGIT_SEARCH, HUD_BASE_SIZE, TicketGuard


def _entry_page(digit_glyph: np.ndarray | None) -> np.ndarray:
    """A 1612x720 frame with a bright button fill inside the cost window."""
    img = np.zeros((HUD_BASE_SIZE[1], HUD_BASE_SIZE[0], 3), dtype=np.uint8)
    img[:] = (90, 60, 40)
    box = COST_DIGIT_SEARCH
    # Bright yellow button plate behind the digit (V ~238 on the real frame).
    img[box.y - 12:box.y + box.h + 12, box.x - 40:box.x + box.w + 20] = (40, 215, 240)
    if digit_glyph is not None:
        glyph = cv2.resize(digit_glyph, (10, 14), interpolation=cv2.INTER_NEAREST)
        h, w = glyph.shape[:2]
        cx, cy = box.x + (box.w - w) // 2, box.y + (box.h - h) // 2
        img[cy:cy + h, cx:cx + w][glyph > 0] = (30, 60, 90)   # dark brown digit
    return img


def _one_glyph() -> np.ndarray:
    """A '1'-shaped glyph, matching the real 10x14 component."""
    g = np.zeros((14, 10), dtype=np.uint8)
    g[0:14, 4:6] = 255
    g[10:14, 2:8] = 255
    g[0:3, 5:7] = 255
    return g


def test_round_cost_reader_reads_the_button_digit():
    """The real entry frame read 1 as the price of one round.

    This is a *price*, so it must land in `round_cost` and leave `count` (the
    balance) unset. A price written into `count` would let a `count > 0` gate
    check approve spending without knowing the balance at all.
    """
    reading = TicketGuard.read_round_cost_from_image(_entry_page(_one_glyph()))
    assert reading.round_cost == 1
    assert reading.count is None, "a price is not a balance"
    assert reading.source == "mulai_button"
    assert not reading.known, "a price-only reading cannot claim a known balance"


def test_missing_button_digit_fails_closed():
    """No digit in the window must not be reported as zero or as a guess."""
    reading = TicketGuard.read_round_cost_from_image(_entry_page(None))
    assert reading.count is None
    assert reading.round_cost is None
    assert not reading.known
    assert reading.affordable is None
    assert reading.source in {"cost_digit_ambiguous", "cost_digit_unreadable"}


def test_portrait_frame_fails_closed():
    reading = TicketGuard.read_round_cost_from_image(_entry_page(_one_glyph())[:, :720])
    assert reading.count is None
    assert reading.source == "none"


def test_none_image_fails_closed():
    reading = TicketGuard.read_round_cost_from_image(None)
    assert reading.count is None
    assert not reading.known


def test_unreadable_glyph_is_not_reported_as_a_number():
    """A blob that is not a known digit must not be coerced into an integer."""
    blob = np.zeros((14, 10), dtype=np.uint8)
    blob[0:14, 0:10] = 255          # a filled rectangle: no template matches
    reading = TicketGuard.read_round_cost_from_image(_entry_page(blob))
    assert reading.round_cost is None
    assert reading.count is None
    assert reading.source != "mulai_button"


def test_price_alone_never_proves_affordability():
    """Guard against the regression this contract exists for.

    Before the fix the button digit was written into `count`, so a gate doing
    `count > 0` approved the tap while comparing the price against itself. A
    price-only reading must now report affordability as unknown.
    """
    price_only = TicketGuard.read_round_cost_from_image(_entry_page(_one_glyph()))
    assert price_only.affordable is None


def test_balance_and_price_are_compared_separately():
    """balance 43, price 1 (the live numbers) is affordable; balance 0 is not."""
    from core.ticket_guard import TicketReading

    healthy = TicketReading(count=43, confidence=0.85, round_cost=1)
    assert healthy.affordable is True
    exact = TicketReading(count=1, confidence=0.85, round_cost=1)
    assert exact.affordable is True
    short = TicketReading(count=0, confidence=0.85, round_cost=1)
    assert short.affordable is False
    unknown_price = TicketReading(count=43, confidence=0.85, round_cost=None)
    assert unknown_price.affordable is None
