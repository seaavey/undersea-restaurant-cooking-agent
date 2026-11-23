"""Real-device geometry: the stream is NOT the calibrated pixel grid.

Measured on the itel P661N (Android 13, 1612x720 display): the device's
MediaCodec encoder aligns the surface width to a multiple of 16, so scrcpy
delivers **1600x720**, not 1612x720, at every `--max-size` (1600, 1612, 2048) and
with no `--max-size` at all:

    scrcpy --record=out.mkv ...   ->  ffprobe: width=1600 height=720

Reshaping those bytes as 1612 wide sheared the image horizontally (row-to-row
mean absolute difference 18.8 vs 4.7 when shaped correctly), which silently fed
the vision layer garbage while every offline test still passed.

The fix has two halves, and both need coverage:

1. the decoder learns the geometry from ffmpeg instead of assuming it;
2. a frame that differs from the calibrated size is served WITH
   `meta["display_size"]`, so `ActionExecutor` maps it instead of treating frame
   pixels as display pixels (which would drift every tap by 12 px).
"""

from __future__ import annotations

import numpy as np
import pytest

from core.geometry import CoordinateError, FrameMapper
from core.screen_capture import ScrcpyStreamCapture


def _geometry_from_log(log: str) -> tuple[int, int]:
    provider = ScrcpyStreamCapture("unused", width=1612, height=720)
    provider._ffmpeg_stderr_log = log
    return provider._decoded_geometry()


def test_geometry_is_read_from_ffmpegs_rawvideo_line():
    """The authoritative source is what ffmpeg says it is writing."""
    log = ("Stream #0:0: Video: rawvideo (BGR[24] / 0x18524742), "
           "bgr24(pc, gbr/bt709/bt709, progressive), 1600x720, q=2-31")
    assert _geometry_from_log(log) == (1600, 720)


def test_geometry_falls_back_to_the_input_stream_line():
    log = "Stream #0:0: Video: h264 (High), yuv420p, 1612x720, 59.94 tbr, 1k tbn"
    assert _geometry_from_log(log) == (1612, 720)


def test_geometry_is_never_assumed_when_ffmpeg_says_nothing_about_it():
    """Failing closed beats shearing every frame."""
    with pytest.raises(Exception) as excinfo:
        _geometry_from_log("Some unrelated ffmpeg chatter with no dimensions")
    assert "refusing to assume" in str(excinfo.value)


def test_the_measured_1600x720_stream_maps_onto_the_1612x720_display():
    """A 12-px narrower frame must map, not be rejected or relabelled."""
    mapper = FrameMapper(frame_width=1600, frame_height=720,
                         display_width=1612, display_height=720)

    # The real device ratio is 1612/1600 = 1.0075 in x and 1.0 in y. That is a
    # 0.75% difference — inside the 2% tolerance, because the encoder cropped a
    # sliver rather than letterboxing.
    assert mapper.validate() is None
    # The rightmost frame pixel maps to 1599 * (1612/1600) = 1610.9 -> 1610,
    # which is inside the display. The clamp to display_width-1 is the safety
    # net, not the expected path.
    mapped = mapper.map_point((1599, 359))
    assert mapped.x == 1610
    # The left edge and the vertical axis must not drift: a tap in the middle of
    # the screen has to stay in the middle.
    assert mapper.map_point((800, 360)).x == 806
    assert mapper.map_point((800, 360)).y == 360


def test_a_letterboxed_frame_is_still_refused():
    """Tolerance must not become a licence to accept any shape."""
    mapper = FrameMapper(frame_width=1600, frame_height=720,
                         display_width=1612, display_height=1080)
    with pytest.raises(CoordinateError, match="aspect"):
        mapper.validate()


def test_the_narrow_stream_is_wide_enough_that_the_scale_is_under_one_percent():
    """Document the size of the correction a tap undergoes.

    If a future encoder change made this crop large, the 2% aspect tolerance
    would have to be revisited — so pin the measured magnitude.
    """
    mapper = FrameMapper(1600, 720, 1612, 720)
    sx, sy = mapper.scale()
    assert abs(sx - 1.0) < 0.01, f"x scale drifted to {sx}"
    assert sy == 1.0


def test_vision_coordinates_on_a_narrow_frame_are_not_mistaken_for_display_ones():
    """The failure this guards: treating 1600-space pixels as 1612-space.

    On the real screen the Mulai button's calibrated box is x=1257..1533. In a
    1600-wide frame the same button sits 12 px further left in display terms; a
    point at frame x=1257 would be tapped at display x=1257 without mapping.
    """
    frame_point = 1257
    mapper = FrameMapper(1600, 720, 1612, 720)
    mapped = mapper.map_point((frame_point, 600))
    assert mapped.x != frame_point, "unmapped would be a silent 6-12 px drift"
    assert mapped.x == 1266
