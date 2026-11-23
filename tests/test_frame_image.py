"""A cached pixel array must never be trusted blindly.

`FrameRecord.bgr` exists so a capture backend that already decoded the screen
does not force everyone downstream to re-decode the PNG. That shortcut is only
safe while the array provably belongs to the frame: a stale or wrong-sized array
would be silently treated as the current screen, which is exactly the unproven
claim this project forbids. These tests pin the fallback.
"""

from __future__ import annotations

import numpy as np

from core.screen_capture import encode_png, frame_image
from core.types import FrameRecord


def _frame(w: int = 40, h: int = 20) -> FrameRecord:
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, :, 1] = 200
    png = encode_png(img)
    return FrameRecord(png=png, timestamp=0.0, width=w, height=h)


def test_cached_array_is_used_when_it_matches_the_frame():
    rec = _frame()
    rec.bgr = np.full((20, 40, 3), 7, dtype=np.uint8)
    out = frame_image(rec)
    assert out.shape == (20, 40, 3)
    assert int(out.max()) == 7, "the cached array, not the PNG, must be returned"


def test_no_cached_array_falls_back_to_png():
    rec = _frame()
    out = frame_image(rec)
    assert out.shape == (20, 40, 3)
    assert int(out[:, :, 1].max()) == 200, "decoded PNG content expected"


def test_wrong_sized_cached_array_falls_back_to_png():
    """A mismatched array is stale; decoding the PNG is the honest choice."""
    rec = _frame()
    rec.bgr = np.full((99, 99, 3), 7, dtype=np.uint8)
    out = frame_image(rec)
    assert out.shape == (20, 40, 3)
    assert int(out[:, :, 1].max()) == 200


def test_four_channel_array_is_rejected():
    """BGRA is not BGR; a 4-channel buffer must not reach a BGR detector."""
    rec = _frame()
    rec.bgr = np.full((20, 40, 4), 7, dtype=np.uint8)
    out = frame_image(rec)
    assert out.shape == (20, 40, 3)
    assert int(out[:, :, 1].max()) == 200


def test_two_dimensional_cached_array_falls_back_to_png():
    """A grayscale leftover is not a screen; never hand it to a BGR detector."""
    rec = _frame()
    rec.bgr = np.full((20, 40), 7, dtype=np.uint8)
    out = frame_image(rec)
    assert out.ndim == 3
    assert int(out[:, :, 1].max()) == 200
