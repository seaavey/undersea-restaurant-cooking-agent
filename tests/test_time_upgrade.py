"""Session-clock reading and Waktu level inference.

Evidence pinned here (reference Android device, 2026-11-23):
    * a real gameplay frame's clock badge shows "90" -- read by a human from a
      magnified crop, then matched at 0.943 confidence by this reader;
    * the Tingkatkan > Tingkatkan Kemampuan panel states the Waktu levels as
      60 / 90 / 120 seconds per round (also in
      assets/knowledge/shop_upgrades_2026.yaml, which marks them unverified);
    * level 2 (90 s) is therefore the level this account had -- but ONLY because
      a full round ran 90 s. A watchdog-cut round measures the caller's limit.

The synthetic tests below lock the thresholds that were measured on that frame;
the fixture-free ones lock the fail-closed rules.
"""

from __future__ import annotations

import cv2
import numpy as np

from core.time_upgrade import (INSUFFICIENT_EVIDENCE, TIME_UPGRADE_SECONDS,
                               TIMER_DIGITS_BOX, TIMER_DIGITS_DIR, UNVERIFIED,
                               infer_level, read_timer_from_image)


def _badge_frame(ink: str | None) -> np.ndarray:
    """A 1612x720 frame with the dark top banner and optional bright glyphs."""
    img = np.zeros((720, 1612, 3), dtype=np.uint8)
    img[:] = (30, 30, 30)
    bx, by, bw, bh = TIMER_DIGITS_BOX
    # The bar behind the digits sits at grey ~26-40 (measured).
    img[by:by + bh, bx:bx + bw] = (38, 38, 38)
    if ink:
        glyphs = {"9": _glyph("9"), "0": _glyph("0")}
        x = bx + 5
        for ch in ink:
            g = glyphs[ch]
            h, w = g.shape[:2]
            img[by + 8:by + 8 + h, x:x + w][g > 0] = (200, 200, 200)
            x += 11
    return img


def _glyph(name: str) -> np.ndarray:
    """The shipped clock glyph, resized to the measured 9x14 on-frame size.

    Using the real harvested templates instead of hand-drawn shapes keeps the
    test honest: a hand-drawn "0" once matched as "1" and hid a scale mismatch
    between two glyph families.
    """
    tpl = cv2.imread(str(TIMER_DIGITS_DIR / f"digit_{name}.png"), cv2.IMREAD_GRAYSCALE)
    assert tpl is not None, f"missing clock template digit_{name}.png"
    return (cv2.resize(tpl, (9, 14), interpolation=cv2.INTER_AREA) > 128).astype(np.uint8) * 255


# ------------------------------------------------------------------ the clock
def test_clock_reads_two_digits():
    reading = read_timer_from_image(_badge_frame("90"))
    assert reading.seconds == 90
    assert reading.source == "session_clock"
    assert reading.known


def test_blank_badge_is_not_a_zero_reading():
    """A missing badge must not read as '0 seconds'."""
    reading = read_timer_from_image(_badge_frame(None))
    assert reading.seconds is None
    assert reading.source == "no_digits"


def test_portrait_frame_fails_closed():
    reading = read_timer_from_image(_badge_frame("90")[:, :720])
    assert reading.seconds is None
    assert reading.source == "none"


def test_missing_image_fails_closed():
    assert read_timer_from_image(None).seconds is None


# ------------------------------------------------------------------ the level
def test_level_seconds_constant_matches_the_recorded_panel_text():
    """Guards the constant only.

    The values were read by a human from a screenshot of the upgrade panel; this
    test cannot see that screenshot and does not re-read it. It fails if the
    constant is edited without updating the evidence, nothing more.
    """
    assert TIME_UPGRADE_SECONDS == {1: 60, 2: 90, 3: 120}


def test_completed_90_second_round_verifies_level_two():
    """Locks the inference rule, not a measured round.

    The duration is supplied by the test. What this pins is that a *completed*
    90 s round maps to level 2 and is marked verified; it is not evidence that a
    90 s round was ever observed.
    """
    result = infer_level(90.0, round_completed=True)
    assert result.level == 2
    assert result.verified


def test_completed_60_and_120_second_rounds_verify_their_levels():
    assert infer_level(60.0, round_completed=True).level == 1
    assert infer_level(119.4, round_completed=True).level == 3


def test_watchdog_cut_round_never_verifies_a_level():
    """The 45 s round we actually ran proves the watchdog limit, not the level."""
    result = infer_level(45.0, round_completed=False)
    assert result.level is None
    assert result.status == UNVERIFIED
    assert "watchdog" in result.reason


def test_no_measurement_is_insufficient_evidence():
    result = infer_level(None, round_completed=True)
    assert result.level is None
    assert result.status == INSUFFICIENT_EVIDENCE


def test_duration_matching_no_level_is_reported_as_such():
    result = infer_level(73.0, round_completed=True)
    assert result.level is None
    assert result.status == "no_matching_level"
