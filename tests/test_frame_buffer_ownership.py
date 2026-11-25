"""Frame-buffer ownership: a copy must happen exactly where it is needed.

`LatestFrameBuffer.publish` supports two intents:

  copy  (default) — the buffer takes its own copy; a producer that reuses its
                    decode array cannot rewrite a frame a consumer is reading;
  adopt           — ownership transfers; the caller must never touch the array
                    again. Measured saving: 0.557 ms and 3.3 MiB peak RSS per
                    frame at 1612x720.

The scrcpy decoder can adopt because it builds a fresh array per frame and never
reuses it. `AsyncCapture` must copy because it keeps `self._last_record` alive.
These tests pin the semantics, so an "optimisation" that adopts where ownership is
not actually transferred fails here rather than as a corrupt stream.
"""

from __future__ import annotations

import threading

import numpy as np
import pytest

from core.screen_capture import LatestFrameBuffer


def test_copy_intent_is_isolated_from_later_mutation_of_the_source():
    buf = LatestFrameBuffer()
    source = np.zeros((4, 4, 3), dtype=np.uint8)
    buf.publish(source, intent="copy")
    source[:] = 255                       # producer reuses its buffer
    frame = buf.latest()
    assert frame is not None
    got = frame.bgr
    assert got.max() == 0, "copy intent must not alias the producer's array"
    assert buf.copies == 1 and buf.adoptions == 0


def test_adopt_intent_keeps_the_identity_and_skips_the_copy():
    buf = LatestFrameBuffer()
    source = np.full((4, 4, 3), 7, dtype=np.uint8)
    buf.publish(source, intent="adopt")
    frame = buf.latest()
    assert frame is not None
    got = frame.bgr
    assert got is source, "adopt must publish the caller's array, not a copy"
    assert buf.adoptions == 1 and buf.copies == 0


def test_default_intent_is_copy():
    """A call site that says nothing must get the safe behaviour."""
    buf = LatestFrameBuffer()
    source = np.zeros((2, 2, 3), dtype=np.uint8)
    buf.publish(source)
    frame = buf.latest()
    assert frame is not None
    assert frame.bgr is not source
    assert buf.copies == 1


def test_adopt_requires_a_real_array():
    buf = LatestFrameBuffer()
    with pytest.raises(ValueError, match="requires a real array"):
        buf.publish(b"not-an-array", intent="adopt")


def test_unknown_intent_is_refused():
    buf = LatestFrameBuffer()
    with pytest.raises(ValueError, match="unknown publish intent"):
        buf.publish(np.zeros((2, 2, 3), dtype=np.uint8), intent="borrow")


def test_adopted_frame_is_still_a_complete_frame():
    """Adoption must not change geometry, sequence or dropped-frame accounting."""
    buf = LatestFrameBuffer()
    for i in range(3):
        buf.publish(np.full((6, 8, 3), i, dtype=np.uint8), intent="adopt")
    frame = buf.latest()
    assert frame is not None
    assert (frame.width, frame.height) == (8, 6)
    assert frame.sequence == 3
    assert int(frame.bgr[0, 0, 0]) == 2


def test_adopt_is_safe_across_threads():
    """The whole point of the buffer: one writer, one reader, no queue growth."""
    buf = LatestFrameBuffer()
    seen = []
    stop = threading.Event()

    def reader():
        last = 0
        while not stop.is_set():
            frame = buf.latest(after_sequence=last, timeout=0.05)
            if frame is None:
                continue
            last = frame.sequence
            seen.append(frame.sequence)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        for i in range(50):
            buf.publish(np.full((4, 4, 3), i % 250, dtype=np.uint8), intent="adopt")
            # The producer must not touch the array after this point, which the
            # scrcpy decoder honours by building a fresh one per frame.
        stop.set()
        t.join(timeout=5)
    finally:
        stop.set()
    assert seen, "the reader never saw a frame"
    assert seen == sorted(seen), "sequence numbers must be monotonic"
    assert buf.adoptions >= 1, "adopt must be the path actually taken"
    assert buf.copies == 0, "adopting producers must not pay for a copy"


def test_buffer_still_overwrites_rather_than_queues():
    buf = LatestFrameBuffer()
    for i in range(10):
        buf.publish(np.full((2, 2, 3), i, dtype=np.uint8), intent="adopt")
    frame = buf.latest()
    assert frame is not None
    assert int(frame.bgr[0, 0, 0]) == 9, "only the newest frame may survive"
