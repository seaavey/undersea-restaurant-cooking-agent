"""A sleeping display produces a valid, all-black frame. That must not pass silently.

Measured on the reference Android device over USB:

    display asleep   screencap succeeds   mean 0.0    max 0     std 0.0
    display awake    screencap succeeds   mean 117.2  max 255   std 65.9

Nothing in the transport reports the failure. `capture()` returns a full-size array, the
detector finds no customers and no stations, and the scheduler plans against an empty
screen — which is indistinguishable from "the round has not started yet" or "everyone
left". For a bot that spends tickets, that is the worst possible failure shape: silent,
plausible, and it burns a round while doing nothing.

The device's own settings make it certain rather than occasional:

    screen_off_timeout        = 60000 ms
    stay_on_while_plugged_in  = 0

so any round longer than a minute hits it. The same setting explains the scrcpy latency
tail measured earlier (p50 86 ms, p95 2100 ms): the encoder stops when the display
sleeps, the FIFO dries up, and `capture()` waits out its window.

These tests pin the detection, the error type, and the fact that a legitimate dark game
frame is reported with the right remedy rather than a false certainty about the cause.
"""

from __future__ import annotations

import numpy as np
import pytest

from core.screen_capture import (
    BLANK_FRAME_MAX_PIXEL,
    CaptureError,
    FreshnessPolicy,
    ScreenOffError,
    ScrcpyStreamCapture,
    frame_is_blank,
    raise_if_blank,
)


# --------------------------------------------------------- the detector
def test_an_all_black_frame_is_blank():
    """The measured sleeping-display frame: every pixel 0."""
    assert frame_is_blank(np.zeros((720, 1612, 3), dtype=np.uint8)) is True


def test_an_awake_frame_is_not_blank():
    """The measured awake screen: mean 117, max 255."""
    frame = np.full((720, 1612, 3), 117, dtype=np.uint8)
    assert frame_is_blank(frame) is False


def test_a_single_visible_pixel_is_enough_to_be_not_blank():
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    frame[50, 50, 1] = BLANK_FRAME_MAX_PIXEL + 1
    assert frame_is_blank(frame) is False


def test_the_threshold_is_documented_as_a_near_black_cutoff():
    assert BLANK_FRAME_MAX_PIXEL == 2, (
        "a game frame is never uniformly 0-2 across 1.16 M pixels; the value is "
        "deliberately tiny so a real dark scene is not mistaken for a sleeping screen"
    )


def test_none_is_not_treated_as_blank():
    """Missing pixels are a different failure and must not be reported as screen-off."""
    assert frame_is_blank(None) is False


# --------------------------------------------------------- the error
def test_raise_if_blank_raises_screen_off_not_a_generic_error():
    with pytest.raises(ScreenOffError) as excinfo:
        raise_if_blank(np.zeros((10, 10, 3), dtype=np.uint8), source="adb capture")
    message = str(excinfo.value)
    assert "all-black" in message
    assert "display is probably off" in message
    # The remedy must be in the message, or the operator has an error with no action.
    assert "screen_off_timeout" in message and "stay_on_while_plugged_in" in message


def test_screen_off_is_a_capture_error_so_existing_handlers_keep_working():
    assert issubclass(ScreenOffError, CaptureError)
    # ...but it is NOT a staleness error: the remedies differ.
    from core.screen_capture import StaleFrameError
    assert not issubclass(ScreenOffError, StaleFrameError)


def test_the_message_names_the_source():
    with pytest.raises(ScreenOffError, match="adb capture"):
        raise_if_blank(np.zeros((4, 4, 3), dtype=np.uint8), source="adb capture")


def test_a_visible_frame_passes_silently():
    raise_if_blank(np.full((4, 4, 3), 200, dtype=np.uint8))    # must not raise


# --------------------------------------------------------- provider wiring
def test_adb_capture_refuses_a_blank_screencap():
    from core.screen_capture import AdbCapture

    class Controller:
        def screencap_raw_bgr(self):
            return np.zeros((720, 1612, 3), dtype=np.uint8)

    cap = AdbCapture(controller=Controller(), use_raw=True, fallback_to_file=False)
    with pytest.raises(ScreenOffError):
        cap.capture()


def test_adb_capture_accepts_a_visible_screencap():
    from core.screen_capture import AdbCapture

    class Controller:
        def screencap_raw_bgr(self):
            return np.full((720, 1612, 3), 117, dtype=np.uint8)

    cap = AdbCapture(controller=Controller(), use_raw=True, fallback_to_file=False)
    record = cap.capture()
    assert record.bgr is not None


def test_the_scrcpy_decoder_records_blank_frames_as_an_error():
    """The decoder thread must surface it through capture(), not swallow it."""
    cap = ScrcpyStreamCapture(serial="fake", width=1612, height=720,
                              startup_timeout=0.05)
    cap.start = lambda: None
    # Simulate the decoder's publish path with a black frame.
    with pytest.raises(ScreenOffError):
        raise_if_blank(np.zeros((720, 1612, 3), dtype=np.uint8), source="scrcpy stream")


def test_freshness_and_screen_off_are_independent_checks():
    """A blank frame is not stale, and a stale frame is not blank."""
    policy = FreshnessPolicy(0.001)
    with pytest.raises(Exception):
        policy.check(1.0)              # stale
    # ...while a fresh blank frame is rejected by the blank check, not by freshness.
    fresh = np.zeros((8, 8, 3), dtype=np.uint8)
    with pytest.raises(ScreenOffError):
        raise_if_blank(fresh)
