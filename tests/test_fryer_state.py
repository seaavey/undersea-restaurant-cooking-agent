"""Fryer state reader: what the pixels can and cannot prove.

The numbers here come from a manual cooking session (logs/state_evidence_fryer.md,
recording rec-20261122-132141). Two independent cycles of the same two dishes
were captured, so the separation between empty and occupied is measured, not
chosen. The tests below lock the *claims* the reader is allowed to make.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from core.fryer_state import (EMPTY_BASELINE, FILLED_REFERENCE, FILL_DELTA,
                              FRYER_BASKETS, classify, read_baskets)

REAL = Path(__file__).resolve().parents[1] / "assets" / "fixtures" / "real"
FRAME = REAL / "006.png"


def _blank_basket(color: tuple[float, float, float] | None = None) -> np.ndarray:
    """A frame whose baskets read a chosen BGR mean.

    With no argument each basket is painted with *its own* empty baseline; with
    a colour, every basket gets that colour. The two baskets have different
    baselines (they are different pixels), so a single shared colour is never a
    valid "all empty" frame.
    """
    img = np.zeros((720, 1612, 3), dtype=np.uint8)
    for name, box in FRYER_BASKETS.items():
        x1, y1, x2, y2 = box
        img[y1:y2, x1:x2] = color if color is not None else EMPTY_BASELINE[name]
    return img


def test_empty_and_filled_baselines_are_far_apart():
    """If these ever drift together the reader would be coin-flipping.

    Measured separation is 8.6 (left) / 7.9 (right) against a 5.5 threshold;
    requiring 1.3x keeps real margin without pretending it is enormous.
    """
    for name in FRYER_BASKETS:
        empty = np.array(EMPTY_BASELINE[name])
        filled = np.array(FILLED_REFERENCE[name])
        assert np.linalg.norm(empty - filled) > 1.3 * FILL_DELTA


def test_empty_frame_reads_idle_not_occupied():
    reading = read_baskets(_blank_basket())
    assert not reading.any_filled
    assert classify([reading] * 3).state == "idle"


def test_filled_frame_reads_occupied():
    img = _blank_basket(FILLED_REFERENCE["right"])
    reading = read_baskets(img)
    assert reading.baskets["right"].filled
    assert classify([reading] * 3).state == "occupied"


def test_reader_never_claims_cooking_or_ready():
    """The core safety property: occupancy is the strongest claim pixels support."""
    for color in (EMPTY_BASELINE["left"], FILLED_REFERENCE["left"], (10, 10, 10)):
        reading = read_baskets(_blank_basket(color))
        for n in range(1, 6):
            state = classify([reading] * n).state
            assert state in {"idle", "occupied", "unknown"}


def test_one_empty_frame_is_not_enough_to_claim_idle():
    """A single empty reading is the animation frame before the drop-in."""
    empty = read_baskets(_blank_basket())
    filled = read_baskets(_blank_basket(FILLED_REFERENCE["left"]))
    assert classify([filled, empty]).state == "unknown"
    assert classify([empty, empty, empty]).state == "idle"


def test_no_frames_is_unknown_not_a_guess():
    assert classify([]).state == "unknown"


@pytest.mark.skipif(not FRAME.exists(), reason="real frame missing")
def test_real_frame_baskets_are_readable():
    import cv2

    img = cv2.imread(str(FRAME))
    assert img is not None
    reading = read_baskets(img)
    assert set(reading.baskets) == {"left", "right"}
    for basket in reading.baskets.values():
        assert basket.mean_bgr[0] > 0  # actually sampled pixels, not zeros
