"""Dynamic round-timer regression tests (Phase 2 of the v2 validation).

The 2026-11-23 round lost ~35 s of a 120 s round because a configured 90 s
*guess* was allowed to report `0.0`, which the scheduler reads as measured truth
("round is over, start nothing"). These tests pin the replacement contract:

* a readable countdown is the authority;
* an unreadable countdown is UNKNOWN, never zero;
* only a positive round-end observation may assert 0.0;
* a spent prior degrades to unknown, so it can never silently disable cooking.

The bar geometry here was measured on the two real frames named in
`core/round_clock.py`; the synthetic frames below reproduce the *states* those
frames showed, and are labelled as synthetic so they are never mistaken for a
replay of real gameplay.
"""

from __future__ import annotations

import numpy as np
import pytest

from core.cooking_scheduler import Planner, WorldState
from core.order_detector import GameObservation, OrderItem, OrderSlot, StationSlot
from core.recipe_engine import Recipe, RecipeBook, Step
from core.round_clock import (
    BAR_FILL_FULL,
    BAR_STALE_SECONDS,
    BAR_TRACK_X0,
    BAR_TRACK_X1,
    BAR_TRACK_Y0,
    BAR_TRACK_Y1,
    ClockState,
    RoundClock,
    fraction_to_remaining,
    measure_bar_fill,
)
from core.types import Box, Point

FRAME_W, FRAME_H = 1612, 720


# --------------------------------------------------------------------------- frames
def _banner_frame(fill: float, *, ended: bool = False, amber_left: bool = False) -> np.ndarray:
    """A 1612x720 frame whose banner carries a bar filled to `fill`.

    Not a gameplay frame: it paints only the measured bar track so the geometry
    assertions are exact. `ended=True` reproduces the round-end presentation
    (drained track repainted warm), measured at 0.44 warm coverage.
    `amber_left=True` reproduces a MID-DRAIN bar: the remaining fill has turned
    amber but the round is still running. That state ended the 2026-11-23 v2
    round early and must never be classified as a round end.
    """
    img = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    track_w = BAR_TRACK_X1 - BAR_TRACK_X0
    ncols = int(round(track_w * max(0.0, min(1.0, fill))))
    for y in range(BAR_TRACK_Y0, BAR_TRACK_Y1):
        if ncols:
            if amber_left:
                # Mid-drain: the bar has turned amber at its tip but still holds
                # green behind it. The real 0.431-fill sample had 0 green-free
                # columns, so pure amber is NOT what a live bar looks like.
                split = max(1, ncols // 3)
                img[y, BAR_TRACK_X0:BAR_TRACK_X0 + split] = (79, 208, 30)
                img[y, BAR_TRACK_X0 + split:BAR_TRACK_X0 + ncols] = (40, 170, 235)
            else:
                # BGR green, sat/val chosen to clear the measured mask thresholds.
                img[y, BAR_TRACK_X0:BAR_TRACK_X0 + ncols] = (79, 208, 30)
        if ended:
            # Round-end repaint: warm across the track and NO green anywhere.
            # Measured on both real round-end frames: 0 green columns, 76-123
            # warm columns at 0.35-0.56 fill.
            x2 = BAR_TRACK_X0 + int(track_w * 0.44)
            img[y, BAR_TRACK_X0:x2] = (40, 170, 235)
    return img


def _blank_frame() -> np.ndarray:
    """A frame with no banner at all: the countdown cannot be read."""
    return np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)


# --------------------------------------------------------------------------- helpers
def station(sid: str, state: str = "idle", conf: float = 0.9) -> StationSlot:
    return StationSlot(id=sid, open_point=Point(10, 10), box=Box(0, 0, 40, 40),
                       state=state, progress=0.0, progress_confidence=0.9,
                       product=None, confidence=conf)


def customer(cid: str, items: list[tuple[str, int]]) -> OrderSlot:
    return OrderSlot(id=cid, order_box=Box(0, 0, 100, 200), tap_point=Point(50, 100),
                     items=[OrderItem(food=f, quantity=q) for f, q in items],
                     confidence=0.95, order_confidence=0.95, deadline_fill=0.6,
                     deadline_confidence=0.9)


def recipe(name: str, stations: tuple[str, ...] = ("fryer_fries",),
           duration: float = 1.7) -> Recipe:
    steps = [Step("assign_station", {"station": s}) for s in stations]
    steps += [Step("assemble", {"item": name}), Step("serve", {"customer": "any"})]
    return Recipe(name=name, steps=steps, validated=True, duration_hint=duration)


def book(*recipes: Recipe) -> RecipeBook:
    rb = RecipeBook(None)
    rb.recipes = {r.name: r for r in recipes}
    return rb


# ============================================================ 1. countdown 120 s
def test_a_full_bar_on_a_120s_round_reads_as_about_120_seconds():
    clock = RoundClock(round_seconds=120, started_at=0.0)
    sample = clock.observe(_banner_frame(BAR_FILL_FULL), now=0.0)

    assert sample.state is ClockState.MEASURED
    assert sample.fraction is not None and sample.fraction > 0.9
    assert sample.remaining is not None and sample.remaining >= 115
    assert clock.remaining_seconds() >= 115


def test_a_half_full_bar_reads_roughly_half_the_round():
    clock = RoundClock(round_seconds=120, started_at=0.0)
    sample = clock.observe(_banner_frame(BAR_FILL_FULL * 0.5), now=0.0)
    assert sample.state is ClockState.MEASURED
    assert 50 <= sample.remaining <= 70


# ============================================== 2. countdown across an animation
def test_an_animation_frame_that_hides_the_bar_does_not_zero_the_clock():
    """A transition frame (card animation, banner slide) must not end the round."""
    clock = RoundClock(round_seconds=120, started_at=0.0)
    first = clock.observe(_banner_frame(BAR_FILL_FULL), now=0.0)
    assert first.state is ClockState.MEASURED

    mid = clock.observe(_blank_frame(), now=1.0)
    # The bar was unreadable, so the answer is no longer a measurement. It falls
    # back to the elapsed-time estimate, and crucially it is NOT zero.
    assert mid.state is ClockState.ESTIMATED
    assert mid.confidence < first.confidence
    assert clock.remaining_seconds() is not None
    assert clock.remaining_seconds() > 0.0

    # The bar comes back: the clock resumes from the measurement, not from zero.
    back = clock.observe(_banner_frame(BAR_FILL_FULL * 0.8), now=2.0)
    assert back.state is ClockState.MEASURED
    assert back.remaining and back.remaining > 60


# ================================================== 3. missing countdown entirely
def test_a_frame_with_no_banner_reports_unknown_not_zero():
    clock = RoundClock(round_seconds=None, started_at=0.0)
    sample = clock.observe(_blank_frame(), now=5.0)

    assert sample.state is ClockState.UNKNOWN
    assert sample.remaining is None
    assert clock.remaining_seconds() is None


def test_no_round_length_and_no_banner_is_unknown_rather_than_a_guess():
    clock = RoundClock(round_seconds=None, started_at=0.0)
    sample = clock.observe(_blank_frame(), now=1.0)
    assert sample.state is ClockState.UNKNOWN
    assert clock.remaining_seconds() is None


# ============================================ 4. countdown temporarily unreadable
def test_a_briefly_unreadable_countdown_does_not_hard_stop_the_scheduler():
    """The D1 failure: unreadable -> 0.0 -> every dish refused."""
    planner = Planner(book(recipe("fries")), {"proactive_prep": True},
                      require_validated=True)
    obs = GameObservation(customers=[customer("customer_slot_0", [("fries", 1)])],
                          stations=[station("fryer_fries")])

    clock = RoundClock(round_seconds=120, started_at=0.0)
    clock.observe(_banner_frame(BAR_FILL_FULL), now=0.0)
    clock.observe(_blank_frame(), now=30.0)  # banner hidden by an animation
    remaining = clock.remaining_seconds()
    # An estimate, not zero: the scheduler's time test must not see 0.0 here.
    assert remaining is None or remaining > 0.0

    action = planner.plan(obs, WorldState(), now=30.0, session_remaining=remaining)
    assert action.type == "START_COOKING", (
        "an unreadable countdown must leave cooking enabled; the scheduler skips "
        f"its time test instead (got {action.type}/{action.reason})"
    )


# ================================================= 5. an incorrect fallback value
def test_a_wrong_configured_round_length_cannot_silently_disable_cooking():
    """A too-short configured guess must degrade to unknown when it is spent."""
    clock = RoundClock(round_seconds=90, started_at=0.0,
                       clock_now=0.0)
    # 95 s later the guess is exhausted and the bar is unreadable.
    sample = clock.observe(_blank_frame(), now=95.0)
    assert sample.state is ClockState.UNKNOWN
    assert clock.remaining_seconds() is None, (
        "a spent guess must report unknown, never 0.0 (that is what stopped "
        "cooking 30 s before the round actually ended)"
    )

    planner = Planner(book(recipe("fries")), {"proactive_prep": True},
                      require_validated=True)
    obs = GameObservation(customers=[customer("c0", [("fries", 1)])],
                          stations=[station("fryer_fries")])
    action = planner.plan(obs, WorldState(), now=95.0,
                          session_remaining=clock.remaining_seconds())
    assert action.type == "START_COOKING"


def test_a_measured_bar_outranks_a_wrong_configured_length():
    """Even with a wrong 90 s prior, a readable bar is the authority."""
    clock = RoundClock(round_seconds=90, started_at=0.0)
    sample = clock.observe(_banner_frame(BAR_FILL_FULL), now=0.0)
    assert sample.state is ClockState.MEASURED
    # Scaled by the configured length, so the number is a prior-derived figure —
    # but it is driven by the *measurement* and stays non-zero.
    assert sample.remaining is not None and sample.remaining > 80


# ============================================================ 6. round-end screen
def test_a_confirmed_round_end_reports_measured_zero():
    clock = RoundClock(round_seconds=120, started_at=0.0)
    clock.observe(_banner_frame(BAR_FILL_FULL), now=0.0)
    sample = clock.observe(_blank_frame(), now=141.0, round_end_confirmed=True)

    assert sample.state is ClockState.ENDED
    assert sample.remaining == 0.0
    assert clock.remaining_seconds() == 0.0


def test_a_drained_repainted_bar_is_only_an_end_candidate():
    """A warm drained bar is ambiguous without the explicit end overlay."""
    clock = RoundClock(round_seconds=120, started_at=0.0)
    sample = clock.observe(_banner_frame(0.0, ended=True), now=120.0)

    assert sample.state is ClockState.UNKNOWN
    assert sample.remaining is None
    assert sample.source == "banner_bar_ended_candidate"
    assert clock.remaining_seconds() is None


def test_only_explicit_round_result_overlay_can_confirm_end():
    clock = RoundClock(round_seconds=120, started_at=0.0)
    sample = clock.observe(_banner_frame(0.0, ended=True), now=120.0,
                           round_end_confirmed=True)
    assert sample.state is ClockState.ENDED
    assert sample.remaining == 0.0
    assert sample.source == "round_end_overlay"


def test_a_round_end_is_sticky_across_later_unreadable_frames():
    clock = RoundClock(round_seconds=120, started_at=0.0)
    clock.observe(_blank_frame(), now=0.0, round_end_confirmed=True)
    later = clock.observe(_blank_frame(), now=5.0)
    assert later.state is ClockState.ENDED
    assert clock.remaining_seconds() == 0.0


# ------------------------------------- regression: a mid-drain AMBER bar is not an end
class TestAmberBarMustNotEndTheRound:
    """Measured defect from the 2026-11-23 v2 round.

    The banner fill turns green -> amber -> red as time drains. An earlier
    version of this module treated "warm colour on the track" as the round-end
    presentation, so at t=122.7 s -- with the bar still reading 0.431 (~53 s
    left) -- the clock went ENDED and stayed there. The game kept serving for
    another 16 s, and 6 of the round's 10 abandonments landed inside that window.
    """

    def test_an_amber_bar_with_time_left_reads_as_measured_not_ended(self):
        clock = RoundClock(round_seconds=120, started_at=0.0)
        sample = clock.observe(_banner_frame(0.45, amber_left=True), now=60.0)

        assert sample.state is ClockState.MEASURED, (
            "a mid-drain amber bar still has a real fill and green columns; "
            "reading it as ENDED stops cooking while the game is live"
        )
        assert sample.remaining is not None and sample.remaining > 20

    def test_a_drained_warm_bar_remains_candidate_until_result_overlay(self):
        clock = RoundClock(round_seconds=120, started_at=0.0)
        candidate = clock.observe(_banner_frame(0.0, ended=True), now=120.0)
        assert candidate.state is ClockState.UNKNOWN
        assert candidate.source == "banner_bar_ended_candidate"

        # A later gameplay frame revokes the candidate; this state is not latched.
        recovered = clock.observe(_banner_frame(BAR_FILL_FULL * 0.4), now=121.0)
        assert recovered.state is ClockState.MEASURED
        assert recovered.remaining is not None and recovered.remaining > 20

    def test_a_result_overlay_confirms_the_drained_warm_bar(self):
        clock = RoundClock(round_seconds=120, started_at=0.0)
        sample = clock.observe(_banner_frame(0.0, ended=True), now=120.0,
                               round_end_confirmed=True)
        assert sample.state is ClockState.ENDED
        assert sample.source == "round_end_overlay"


# ================================================================= 7. clock drift
def test_the_elapsed_prior_drifts_but_the_bar_does_not():
    """Two clocks that disagree: the measured bar wins, the prior only estimates.

    A host clock that jumps (this laptop has done it) corrupts any elapsed-time
    estimate. The bar is immune because it is read from the frame.
    """
    clock = RoundClock(round_seconds=120, started_at=0.0)

    # Host clock jumps forward 60 s, but the bar still shows 80% left.
    sample = clock.observe(_banner_frame(BAR_FILL_FULL * 0.8), now=60.0)
    assert sample.state is ClockState.MEASURED
    assert sample.remaining and sample.remaining > 80, (
        "a host-clock jump must not shrink the measured remaining time"
    )


def test_an_elapsed_estimate_reports_lower_confidence_than_a_measurement():
    measured = RoundClock(round_seconds=120, started_at=0.0)
    m = measured.observe(_banner_frame(BAR_FILL_FULL * 0.7), now=0.0)
    estimated = RoundClock(round_seconds=120, started_at=0.0)
    e = estimated.observe(_blank_frame(), now=10.0)

    assert m.state is ClockState.MEASURED and e.state is ClockState.ESTIMATED
    assert m.confidence > e.confidence, (
        "an estimate must not claim the confidence of a measurement"
    )


# ============================== 8. a round that runs past the assumed duration
def test_a_round_running_past_its_assumed_length_keeps_cooking():
    """The exact 2026-11-23 shape: 90 s prior, round still live at t=110 s."""
    clock = RoundClock(round_seconds=90, started_at=0.0)
    # Bar is unreadable on this frame (mid-animation), and the prior is spent.
    sample = clock.observe(_blank_frame(), now=110.0)
    assert sample.state is ClockState.UNKNOWN
    assert clock.remaining_seconds() is None

    planner = Planner(book(recipe("fries")), {"proactive_prep": True},
                      require_validated=True)
    obs = GameObservation(customers=[customer("customer_slot_2", [("fries", 1)])],
                          stations=[station("fryer_fries")])
    action = planner.plan(obs, WorldState(), now=110.0,
                          session_remaining=clock.remaining_seconds())
    assert action.type == "START_COOKING", (
        "cooking must continue past a spent prior; this is the regression that "
        f"cost ~35 s of the previous round (got {action.type}/{action.reason})"
    )


def test_a_long_round_past_the_prior_with_a_readable_bar_still_cooks():
    clock = RoundClock(round_seconds=90, started_at=0.0)
    sample = clock.observe(_banner_frame(BAR_FILL_FULL * 0.4), now=110.0)
    assert sample.state is ClockState.MEASURED
    assert sample.remaining and sample.remaining > 20


# ============================================================ geometry guards
def test_a_portrait_frame_is_refused_rather_than_misread():
    portrait = np.zeros((1612, 720, 3), dtype=np.uint8)
    reading = measure_bar_fill(portrait)
    assert reading.fill is None
    assert reading.source == "portrait"


def test_a_none_frame_is_unknown_not_zero():
    reading = measure_bar_fill(None)
    assert reading.fill is None
    assert not reading.usable


def test_fraction_to_remaining_needs_a_known_round_length():
    assert fraction_to_remaining(0.5, None) is None
    assert fraction_to_remaining(0.5, 0) is None
    full = fraction_to_remaining(BAR_FILL_FULL, 120)
    assert full == pytest.approx(120.0, abs=1.0)
    assert fraction_to_remaining(0.0, 120) == pytest.approx(0.0, abs=1e-6)


# ======================================================= static banner detection
def test_a_bar_that_never_drains_stops_reporting_a_full_round():
    """Measured 2026-11-24: 51/52 samples read 0.991 for the whole round.

    The green mask in that build reads the banner fill behind the "120" text,
    so the fraction never moves. A countdown that has not changed for
    BAR_STALE_SECONDS is not a countdown; the clock must go UNKNOWN rather than
    tell the scheduler it has a full 120 s left for the entire round.
    """
    clock = RoundClock(round_seconds=120, started_at=0.0)
    still = _banner_frame(BAR_FILL_FULL)

    first = clock.observe(still, now=0.0)
    assert first.state is ClockState.MEASURED, "a single frame is still a reading"

    assert clock.observe(still, now=5.0).state is ClockState.MEASURED
    assert clock.observe(still, now=BAR_STALE_SECONDS - 1.0).state is ClockState.MEASURED

    stale = clock.observe(still, now=BAR_STALE_SECONDS + 1.0)
    assert stale.state is not ClockState.MEASURED, (
        "an unchanged bar is not a measurement of remaining time"
    )
    assert stale.source == "elapsed_estimate"
    assert stale.confidence < 0.5, "a prior must not carry a measurement's confidence"
    assert stale.remaining is not None and stale.remaining < 120.0


def test_a_stale_bar_falls_back_to_the_wall_clock_rather_than_a_full_round():
    """The 2026-11-24 failure mode: a static bar froze the clock at 120 s.

    Falling back to the elapsed-time prior is what makes the estimate decline,
    so the scheduler can still reason about whether a dish finishes in time.
    """
    clock = RoundClock(round_seconds=120, started_at=0.0)
    still = _banner_frame(BAR_FILL_FULL)

    early = clock.observe(still, now=0.0)
    assert early.state is ClockState.MEASURED

    late = clock.observe(still, now=100.0)
    assert late.state is ClockState.ESTIMATED
    assert late.remaining is not None and late.remaining < 30.0, (
        "a frozen bar must not keep claiming a full round at t=100 s"
    )
    assert clock.remaining_seconds() == pytest.approx(late.remaining)


def test_a_bar_that_actually_drains_keeps_reporting_seconds():
    """The guard must not punish a real countdown: fractions move every frame."""
    clock = RoundClock(round_seconds=120, started_at=0.0)
    for step in range(20):
        now = float(step) * 5.0
        fill = BAR_FILL_FULL * (1.0 - step / 25.0)
        sample = clock.observe(_banner_frame(fill), now=now)
        assert sample.state is ClockState.MEASURED, f"drained to {fill} at t={now}"
        assert sample.remaining is not None


def test_a_stale_reading_is_measured_again_once_the_bar_moves():
    """A stale bar is not sticky: a bar that starts draining is trusted again."""
    clock = RoundClock(round_seconds=120, started_at=0.0)
    still = _banner_frame(BAR_FILL_FULL)
    clock.observe(still, now=0.0)
    assert clock.observe(still, now=BAR_STALE_SECONDS + 1.0).state is not ClockState.MEASURED

    moved = clock.observe(_banner_frame(BAR_FILL_FULL * 0.6), now=BAR_STALE_SECONDS + 2.0)
    assert moved.state is ClockState.MEASURED
    assert moved.remaining is not None and 60 <= moved.remaining <= 80


def test_without_a_timestamp_a_repeated_reading_is_not_called_stale():
    """Absence of a duration is not evidence of a frozen bar."""
    clock = RoundClock(round_seconds=120, started_at=0.0)
    still = _banner_frame(BAR_FILL_FULL)
    for _ in range(5):
        assert clock.observe(still, now=None).state is ClockState.MEASURED
