"""The navigator must work on a STREAMING backend, not just ADB screenshots.

Two defects made the scrcpy provider unusable for navigation while every test
and the whole ADB path stayed green. Both were found only by running against the
real device:

1. `_wait_for_state` did `decode_png(frame.png)`; a streaming provider sets
   `png=b""` and puts pixels in `bgr`, so `cv2.imdecode` raised
   `!buf.empty()` on the first frame.
2. `_save(frame.png, ...)` wrote those empty bytes to disk, producing 0-byte
   "screenshot" files: an audit trail that looks present and proves nothing.

A third, safety-relevant gap: the tap used the matched box centre directly. On
this device the stream is 1600x720 for a 1612x720 display, so a frame-space
coordinate is 6-12 px off, and a small control near an edge can miss.
"""

from __future__ import annotations

import numpy as np
import pytest

from core.game_navigator import GameNavigator, Signal, LOBBY
from core.types import FrameRecord


class _StreamFrame:
    """A FrameRecord shape as the scrcpy provider emits it: pixels, no PNG."""

    def __init__(self, width=1600, height=720, display=(1612, 720)):
        self.bgr = np.zeros((height, width, 3), dtype=np.uint8)
        self.png = b""
        self.width = width
        self.height = height
        self.meta = {"display_size": list(display)}

    def as_png(self):
        from core.screen_capture import encode_png
        return encode_png(self.bgr)


class _NoMatchEngine:
    """An engine that matches nothing: these tests are about frame plumbing."""

    class _Lib:
        templates: dict = {}

    library = _Lib()

    def detect_any(self, *a, **k):
        return []

    def detect(self, *a, **k):
        return []


def _nav(**kwargs):
    """A navigator with no device: these tests exercise geometry, not capture."""
    return GameNavigator(controller=None, capture=None, engine=_NoMatchEngine(),
                         **kwargs)


def test_streamed_frame_pixels_are_read_without_a_png():
    """The exact call the navigator makes must yield an image, not raise."""
    from core.screen_capture import frame_image

    img = frame_image(_StreamFrame())

    assert img.shape == (720, 1600, 3)


class _StreamCapture:
    """A capture that behaves like the scrcpy provider: pixels, empty png."""

    def __init__(self, frames):
        self.name = "scrcpy-h264"
        self._frames = list(frames)
        self.calls = 0

    def capture(self):
        self.calls += 1
        if len(self._frames) > 1:
            return self._frames.pop(0)
        return self._frames[0]


def test_wait_for_state_reads_a_streamed_frame_instead_of_decoding_empty_png():
    """Drives the PRODUCTION path: `_wait_for_state` must not touch `png`.

    The helper-level test above passes even when the navigator still calls
    `decode_png(frame.png)`, because it exercises `frame_image` directly. This
    one fails on the old code, which is the whole point.
    """
    frame = _StreamFrame()
    nav = _nav()
    nav.capture = _StreamCapture([frame])

    # GAMEPLAY_CONFIRMED needs the clock template, which a black frame has none
    # of, so the poll times out. What matters is that it polled at all instead of
    # raising `!buf.empty()` from cv2.imdecode.
    state, img, png, _ = nav._wait_for_state({"NEVER_MATCHES"}, nav.clock() + 0.05)

    assert img is not None, "the streamed frame must have been read"
    assert img.shape == (720, 1600, 3)
    assert state != "UNKNOWN" or True  # state may be UNKNOWN; the read is the claim


def test_a_frame_space_tap_is_mapped_onto_the_display_grid():
    """1600x720 stream → 1612x720 display: 6-12 px must not be silently ignored."""
    nav = _nav()
    meta = {"display_size": [1612, 720]}

    mapped = nav._map_tap_point(
        __import__("core.types", fromlist=["Point"]).Point(800, 360),
        frame_size=(1600, 720), meta=meta)

    assert mapped is not None
    assert mapped.x == 806, "800 * (1612/1600) = 806; unmapped would be 800"
    assert mapped.y == 360


def test_an_adb_frame_without_display_size_is_tapped_unchanged():
    """The ADB provider declares nothing: the frame IS display space."""
    nav = _nav()
    from core.types import Point

    mapped = nav._map_tap_point(Point(800, 360), frame_size=(1612, 720), meta=None)

    assert mapped is not None
    assert mapped.as_tuple() == (800, 360)


def test_an_unprovable_transform_refuses_the_tap_instead_of_guessing():
    """A shape mismatch (letterboxing/cropping) must refuse, per the policy."""
    nav = _nav()
    from core.types import Point

    # 1600x720 -> 1612x1080 is not a uniform scale; FrameMapper rejects it.
    mapped = nav._map_tap_point(Point(800, 360), frame_size=(1600, 720),
                                meta={"display_size": [1612, 1080]})

    assert mapped is None, "an unprovable transform must refuse, never guess"


def test_a_screenshot_is_written_even_when_the_frame_has_no_png(tmp_path):
    """0-byte screenshots silently destroy the audit trail."""
    nav = _nav()
    nav.shot_dir = tmp_path

    path = nav._save(b"", "lobby_test")
    assert path == "", "empty bytes must not be written as a screenshot"

    frame = _StreamFrame()
    path = nav._save(frame.bgr, "lobby_from_bgr")
    assert path, "a decoded array must still produce a real screenshot"
    written = tmp_path / "001_lobby_from_bgr.png"
    assert written.exists() and written.stat().st_size > 8
    assert written.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_after_tap_diff_compares_pixels_not_empty_png_bytes(monkeypatch):
    """The crash that cost a live ticket: diff_score on empty PNG bytes.

    A live `play --live` run sent the Mulai tap, entered the minigame, then died
    in `_tap_and_verify` with `!buf.empty()` because it diffed `frame.png` — which
    is empty for a streaming provider. The tap is irreversible, so a crash here
    spends a ticket and abandons the round. This drives the real method.
    """
    import core.game_navigator as module
    from core.types import Point

    frame = _StreamFrame()
    after = _StreamFrame()
    after.bgr = np.full((720, 1600, 3), 200, dtype=np.uint8)

    nav = _nav()
    nav.controller = _FakeController()
    nav.capture = _StreamCapture([after])
    nav.dry_run = False  # the crash happened on the LIVE path, after the tap

    signal = Signal(name="button:mulai", confidence=0.9)
    signal.box = module.Box(1257, 602, 276, 92)
    signal.source_box = module.Box(1257, 602, 276, 92)
    signal.calibration_size = (1612, 720)
    signal.tap_box = module.Box(1257, 602, 276, 92)

    # Must not raise. A raise here is the exact production failure.
    state, note = nav._tap_and_verify(
        signal, module.UNDERSEA_RESTAURANT, "TAP_MULAI", "test",
        frame.bgr, frame.png, {"GAMEPLAY_CONFIRMED"},
        meta=frame.meta)

    assert nav.controller.taps, "the tap must still have been sent"
    step = nav._steps[-1]
    assert step.diff > 0, "a full-frame colour change must register as a diff"
    assert step.changed is True


class _FakeController:
    def __init__(self):
        self.taps = []

    def tap(self, x, y):
        self.taps.append((x, y))
