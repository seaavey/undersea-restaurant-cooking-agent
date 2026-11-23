"""Streamed frames must not pay a PNG encode that nothing reads.

Measured on the itel P661N at 1612x720 (`cv2.imencode('.png', ..., compression=1)`,
12 repetitions): **p50 124.9 ms**. `ScrcpyStreamCapture.capture()` was doing that
on every frame even though it already holds the decoded `bgr` array, and the two
in-repo `.png` consumers (`main.py` overlay, round-end screenshot) are off the
per-tick path. Vision reads `frame_image(frame)`, which prefers `bgr`.

Keeping `png` as empty bytes and letting `as_png()` encode on demand turns a
124 ms per-tick tax into a cost paid only by the recorder.
"""

from __future__ import annotations

import numpy as np

from core.screen_capture import encode_png, frame_image
from core.types import FrameRecord


def test_frame_image_prefers_bgr_when_png_is_absent():
    """Vision must not need PNG bytes at all."""
    bgr = np.zeros((48, 64, 3), dtype=np.uint8)
    frame = FrameRecord(png=b"", timestamp=0.0, width=64, height=48, bgr=bgr)
    img = frame_image(frame)
    assert img.shape == (48, 64, 3)
    assert img is bgr, "no copy, no decode: the decoded array is what vision wants"


def test_as_png_encodes_on_demand_from_bgr():
    bgr = np.full((48, 64, 3), 128, dtype=np.uint8)
    frame = FrameRecord(png=b"", timestamp=0.0, width=64, height=48, bgr=bgr)

    assert frame.png == b"", "the empty placeholder must survive until asked"
    data = frame.as_png()
    assert data.startswith(b"\x89PNG\r\n\x1a\n"), "must be a real PNG"


def test_as_png_is_cached_so_a_recorder_does_not_repay_the_encode():
    bgr = np.full((48, 64, 3), 200, dtype=np.uint8)
    frame = FrameRecord(png=b"", timestamp=0.0, width=64, height=48, bgr=bgr)
    first = frame.as_png()
    second = frame.as_png()
    assert first is second, "encoding the same frame twice is pure waste"
    assert frame.png == first, "the cache is exposed through the png attribute"


def test_as_png_returns_existing_bytes_untouched_when_png_was_supplied():
    """An ADB PNG frame must not be re-encoded."""
    png = encode_png(np.zeros((48, 64, 3), dtype=np.uint8))
    frame = FrameRecord(png=png, timestamp=0.0, width=64, height=48)
    assert frame.as_png() is png


def test_as_png_with_neither_png_nor_bgr_raises_instead_of_inventing_a_frame():
    frame = FrameRecord(png=b"", timestamp=0.0, width=64, height=48)
    try:
        frame.as_png()
    except ValueError as exc:
        assert "no valid bgr pixels" in str(exc).lower()
    else:  # pragma: no cover
        raise AssertionError("a frame with no pixels must not yield PNG bytes")
