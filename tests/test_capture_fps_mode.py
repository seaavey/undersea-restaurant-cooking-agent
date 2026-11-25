"""`fps_mode` must be wired, honest about why it is off, and safe when on.

Two separate failure classes are pinned here.

1. A configured option that nothing reads. `confidence_floor` was parsed and then never
   consulted, so it silently did nothing. `capture.scrcpy.fps_mode` must therefore be
   proven to reach the decoder argv, and proven to be absent when it is empty.

2. A "static screen" becoming a capture failure. With `-fps_mode passthrough` ffmpeg
   emits nothing while the picture is unchanged. `capture()` returning the last frame
   (and saying so) is correct; raising would turn "the game is idle" into "the stream
   is broken". The freshness policy, not this method, decides whether that frame is too
   old to act on.

The default stays empty on purpose — the measured duplication numbers are in
config.yaml next to the key — so an unmodified config keeps today's behaviour.
"""
from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from core.screen_capture import BufferedFrame, ScrcpyStreamCapture


def capture(**kw) -> ScrcpyStreamCapture:
    return ScrcpyStreamCapture(serial="fake", **kw)


# ------------------------------------------------------- argv wiring
def test_fps_mode_is_absent_from_the_argv_by_default():
    argv = capture().build_decoder_command()
    assert "-fps_mode" not in argv, (
        "the default must keep ffmpeg's own behaviour; enabling passthrough is an "
        "operator decision"
    )


def test_fps_mode_reaches_the_argv_when_configured():
    argv = capture(fps_mode="passthrough").build_decoder_command()
    assert "-fps_mode" in argv
    assert argv[argv.index("-fps_mode") + 1] == "passthrough"


def test_fps_mode_is_an_output_option_after_the_input():
    """Placed before `-i`, ffmpeg exits with zero frames on stdout."""
    argv = capture(fps_mode="passthrough").build_decoder_command()
    assert argv.index("-fps_mode") > argv.index("-i"), (
        "-fps_mode must follow -i; as an input option ffmpeg produces 0 frames"
    )


def test_fps_mode_is_omitted_not_blank_when_empty():
    argv = capture(fps_mode="").build_decoder_command()
    assert "" not in argv[1:], (
        "an empty value must not emit a bare empty argument to ffmpeg"
    )


# ------------------------------------------------- static-screen behaviour
def _seed(cap: ScrcpyStreamCapture) -> BufferedFrame:
    # Match the provider's declared geometry: a different size is (correctly) treated
    # as a mid-stream geometry change and raises, which would mask what is under test.
    frame = np.full((cap.height, cap.width, 3), 7, dtype=np.uint8)
    cap.buffer.publish(frame, source=cap.name, intent="adopt")
    seeded = cap.buffer.latest()
    assert seeded is not None
    return seeded


def test_a_static_screen_is_served_not_raised_when_passthrough_is_on():
    cap = capture(fps_mode="passthrough", startup_timeout=0.2)
    cap.start = lambda: None            # no device in a unit test
    _seed(cap)
    cap._last_sequence = cap.buffer.sequence

    frame = cap.capture()
    assert frame is not None, "a static screen must not look like a dead stream"
    assert cap.static_repeats == 1
    assert frame.meta.get("static_repeat") is True


def test_a_static_screen_still_raises_without_passthrough():
    """The guard is scoped to the mode that can legitimately emit nothing."""
    cap = capture(fps_mode="", startup_timeout=0.2)
    cap.start = lambda: None
    _seed(cap)
    cap._last_sequence = cap.buffer.sequence

    with pytest.raises(Exception):
        cap.capture()
    assert cap.static_repeats == 0


def test_freshness_still_governs_a_repeated_static_frame():
    """Serving the last frame must not bypass the staleness gate."""
    from core.screen_capture import FreshnessPolicy

    cap = capture(fps_mode="passthrough", startup_timeout=0.2,
                  freshness=FreshnessPolicy(0.001))
    cap.start = lambda: None
    _seed(cap)
    cap._last_sequence = cap.buffer.sequence
    import time
    time.sleep(0.01)

    with pytest.raises(Exception):
        cap.capture()
    assert cap.static_repeats == 1, (
        "the repeat was served, then the freshness policy rejected it — which is the "
        "correct division of responsibility"
    )


def test_a_buffered_frame_is_frozen_so_a_consumer_cannot_be_surprised():
    frame = BufferedFrame(bgr=np.zeros((2, 2, 3), np.uint8), captured_at=0.0,
                          sequence=1, static_repeat=False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        frame.sequence = 2  # type: ignore[misc]


def test_the_static_flag_does_not_mutate_the_published_frame():
    """The frame a consumer already holds must not change under it."""
    cap = capture(fps_mode="passthrough", startup_timeout=0.2)
    cap.start = lambda: None
    seeded = _seed(cap)
    cap._last_sequence = cap.buffer.sequence

    cap.capture()
    again = cap.buffer.latest()
    assert again is not None
    assert again.static_repeat is False, (
        "the buffered copy must stay unmodified; only the returned frame is marked"
    )


# ------------------------------------------------------- config wiring
def test_the_config_default_is_empty_and_the_reason_is_recorded():
    from pathlib import Path

    cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    assert 'fps_mode: ""' in text
    # The number that justifies the option existing must be next to it, or a future
    # reader cannot tell whether it was measured or guessed.
    assert "98.5" in text
