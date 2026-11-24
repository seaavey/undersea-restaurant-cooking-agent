"""Round clock: measure the game's countdown, or report that it is unknown.

The rule this module exists to enforce
--------------------------------------
An unread clock is **unknown**, never zero. The 2026-11-23 round lost ~35 s of a
120 s round because a 90 s *configured guess* was allowed to report `0.0`, which
the scheduler treats as measured truth ("the round is over, start nothing"). A
clock that cannot be read must degrade the *quality* of the answer, never invent
the most pessimistic one.

What can actually be measured
-----------------------------
Two independent signals exist in the top-centre banner, and only one of them is
reliable on real frames:

1. **The green remaining-time bar** (measured, x=708..927, y=20..34 on a
   1612x720 frame). On the two real frames available it reads
   **0.908 of the track at round start** and **0.0 at round end**, where the fill
   has also turned red (mean hue 60.8 -> 18.6, saturation 191 -> 204). This is a
   *fraction*, not seconds, and the "full" point is 0.908 rather than 1.000
   because the track is inset inside the gold frame. It is therefore useful for
   "is there time left" and "did it collapse", not for a second count.
2. **The digit countdown** (three 9x14 glyphs at x=794/805/816, y=22, e.g.
   "120"). Templates exist in two harvested families, but neither separates the
   glyphs on a real frame: scoring the three real glyphs of "120" against all
   ten `hud_digits` gives 1 (0.72, margin +0.15), **2 read as 9** (0.70 vs 0.62),
   and 0 read as 6. Only a two-threshold-wide window happened to produce the
   right answer, which is a coincidence, not a detector. `read_timer_from_image`
   reports `unreadable` for a real frame today and this module does not pretend
   otherwise.

The previous v2 round showed that warm colour and absence of green were not
sufficient to establish lifecycle end. A drained/warm bar is now an UNKNOWN
candidate; only the explicit result-overlay observation can confirm ENDED.

Consequences encoded below
--------------------------
* `RoundClock.sample()` returns a `ClockSample` whose `state` is one of
  `measured`, `estimated`, `unknown`, `ended`.
* `remaining_seconds()` returns `None` for `unknown` — the scheduler then skips
  its "can this dish finish" test rather than refusing every dish.
* Only a **positive** round-end observation may report `ended` (and therefore
  0.0). A drained/warm bar is an `UNKNOWN` end candidate; it is not independently
  validated against live gameplay. The caller confirms only from the explicit
  round-end overlay signal.
* A configured round length is an `estimated` prior: it can be spent, and once
  spent the state becomes `unknown`, never `ended`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import cv2
import numpy as np

# The banner's remaining-time bar, measured on real 1612x720 gameplay frames.
BAR_TRACK_X0 = 708
BAR_TRACK_X1 = 927
BAR_TRACK_Y0 = 20
BAR_TRACK_Y1 = 34

# Fill fraction at round start and at round end, measured on the two real frames
# (002_gameplay_confirmed_TAP_MULAI.png -> 0.972, 003_round_end_CONFIRM_ROUND_END.png
# -> 0.000 with 0.285 of the track repainted orange). The start value is 0.972 and
# not 1.000 because the track is inset inside the gold frame and the fill does not
# start at column 0.
BAR_FILL_FULL = 0.972
BAR_FILL_EMPTY = 0.0

# A background frame scatters pale highlight pixels across the whole track and
# scored 0.32-0.55 in testing; real gameplay and the round-end screen sit at the
# two extremes. Requiring a contiguous fill (not scattered pixels) is what
# separates them, see `measure_bar_fill`.
BAR_MIN_CONTIGUITY = 0.80

# Below this the bar is corroborating evidence of "no time left", but it is not a
# measurement of 0 seconds and does not by itself end the round.
BAR_COLLAPSED_BELOW = 0.05

# Fraction of the track painted orange/red that marks the round-end presentation.
# Measured 0.28 on both round-end frames and 0.0 mid-round, so the cutoff sits in
# the middle of a wide gap rather than at a round number.
BAR_END_COLOUR_ABOVE = 0.15


# A bar that has read the same fraction for this long while the round is still
# running is not a countdown. Measured on the 2026-11-24 live round: 51 of 52
# samples read fraction 0.991 / remaining 120.0 s over 116 s of a 120 s round,
# and the same 0.991 appears in all nine gameplay captures in logs/. The green
# mask covers the whole track there (215 of 219 columns, median V 64, no
# left-anchored step), so what it reads is the banner fill behind the "120"
# text, not a draining bar. Trusting it made round_remaining() report a full
# 120 s for the entire round, which disables every "can this dish still finish"
# test in the scheduler.
BAR_STALE_SECONDS = 20.0
#: Fractions closer than this are the same reading (the mask is quantised to
#: whole columns, so a real drain of 1 column in a 219-wide track is 0.0046).
BAR_STALE_EPSILON = 0.005


class ClockState(str, Enum):
    """How well the remaining playable time is known."""

    MEASURED = "measured"    # the bar was read this frame
    ESTIMATED = "estimated"  # from a configured/derived round length
    UNKNOWN = "unknown"      # cannot be read; do NOT treat as zero
    ENDED = "ended"          # a positive round-end observation


@dataclass(frozen=True)
class BarReading:
    """One read of the banner's remaining-time bar."""

    fill: float | None
    confidence: float
    red_fraction: float = 0.0
    contiguous: bool = False
    source: str = "none"
    # True when the track is drained AND repainted to the round-end colour. That
    # is a presentation change, not a missing bar, so callers must not fall back
    # to an elapsed-time estimate over it.
    ended_presentation: bool = False

    @property
    def usable(self) -> bool:
        return self.fill is not None and self.confidence >= 0.5 and self.contiguous


@dataclass(frozen=True)
class ClockSample:
    """A single timestamped clock observation.

    `remaining` is None whenever the state is `unknown`: callers must branch on
    `state`, not on a zero that was never measured.
    """

    state: ClockState
    remaining: float | None
    fraction: float | None = None
    confidence: float = 0.0
    source: str = "none"
    observed_at: float | None = None

    @property
    def known(self) -> bool:
        return self.state in {ClockState.MEASURED, ClockState.ESTIMATED, ClockState.ENDED}

    @property
    def ended(self) -> bool:
        return self.state is ClockState.ENDED


def measure_bar_fill(img: np.ndarray | None) -> BarReading:
    """Read the remaining-time bar as a fill fraction of its track.

    Contiguity matters more than the raw count: a frame with no bar (menu,
    background, loading) has scattered pale/green pixels across the whole track
    and would otherwise report a plausible-looking fraction. A real bar is one
    unbroken run starting at the track's left edge.
    """
    if img is None or img.ndim < 2:
        return BarReading(None, 0.0, source="no_frame")
    h, w = img.shape[:2]
    if w <= h:  # portrait: this ROI is meaningless
        return BarReading(None, 0.0, source="portrait")

    sx = w / 1612.0
    x0, x1 = int(BAR_TRACK_X0 * sx), int(BAR_TRACK_X1 * sx)
    y0, y1 = BAR_TRACK_Y0, BAR_TRACK_Y1
    if x1 > w or y1 > h or x0 < 0 or x1 - x0 < 10:
        return BarReading(None, 0.0, source="out_of_frame")

    roi = img[y0:y1, x0:x1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    # The fill changes colour as time drains: green -> amber -> red. Measured on
    # real frames: a fresh round is 0.89 green / 0.00 amber, and the round-end
    # card is 0.00 green / 0.44 amber / 0.02 red. Amber is therefore NOT a
    # round-end signal on its own -- treating it as one ended the 2026-11-23 v2
    # round at t=122.7 s while the bar still held 0.431 (53 s left) and the game
    # went on serving for another 16 s. Only a DRAINED track is evidence.
    green = (hue >= 35) & (hue <= 85) & (sat >= 80) & (val >= 45)
    warm = (((hue <= 35) | (hue >= 170)) & (sat >= 120) & (val >= 70))
    warm_cols = warm.any(axis=0)
    green_cols = green.any(axis=0)
    # The live fill counts whether it is green OR amber: mid-drain the bar turns
    # amber while still holding real time. Only the drained round-end state has
    # no fill at all.
    cols = green_cols | warm_cols
    n = int(cols.size)
    if n == 0:
        return BarReading(None, 0.0, source="empty_roi")

    filled = int(cols.sum())
    fill = filled / n
    warm_frac = float(warm.sum()) / float(warm.size)
    red_frac = warm_frac
    has_green = bool(green_cols.any())  # kept for diagnostics
    idx = np.nonzero(cols)[0]
    contiguous = False
    density = 0.0
    if idx.size:
        span = int(idx[-1] - idx[0]) + 1
        starts_left = int(idx[0]) <= max(2, int(0.06 * n))
        density = filled / span if span else 0.0
        contiguous = bool(starts_left and density >= BAR_MIN_CONTIGUITY)

    confidence = 0.0
    # The warm drained bar is an END_CANDIDATE, not a terminal signal. Only an
    # independently observed result overlay can make ENDED authoritative.
    if warm_frac >= BAR_END_COLOUR_ABOVE and not has_green:
        return BarReading(round(fill, 3), 0.9, round(red_frac, 3), False,
                          source="banner_bar_ended_candidate", ended_presentation=True)
    if contiguous:
        # A contiguous run is the strongest evidence available from this bar.
        confidence = min(1.0, 0.5 + 0.5 * density)
    return BarReading(round(fill, 3), round(confidence, 3), round(red_frac, 3),
                      contiguous, source="banner_bar")


def fraction_to_remaining(fill: float, round_seconds: float | None) -> float | None:
    """Convert a bar fraction into seconds using a *known* round length.

    The bar reports a fraction of the track, and the track's full point is
    BAR_FILL_FULL rather than 1.0 (measured: 0.908 at round start), so the
    fraction is normalised before scaling. Without a round length there is no
    seconds answer and the caller must stay in `unknown`/`measured-fraction`
    space instead of inventing one.
    """
    if round_seconds is None or round_seconds <= 0:
        return None
    span = max(BAR_FILL_FULL - BAR_FILL_EMPTY, 1e-6)
    norm = (fill - BAR_FILL_EMPTY) / span
    return max(0.0, min(1.0, norm)) * round_seconds


class RoundClock:
    """Tracks the round clock across frames, with explicit uncertainty.

    `round_end_confirmed` is the only path to `ClockState.ENDED`. It is set by
    the caller from a positive round-end observation (`nav:round_confirm`), which
    is a different signal from the bar and must not be inferred from it.
    """

    def __init__(self, round_seconds: float | None = None,
                 started_at: float | None = None,
                 clock_now: float | None = None):
        self.round_seconds = round_seconds
        self.started_at = started_at
        self._last: ClockSample | None = None
        self._ended = False
        self._first_seen: float | None = clock_now
        # Stale-bar tracking: the fraction last seen and when it last changed.
        self._still_since: float | None = None
        self._still_fill: float | None = None

    # ------------------------------------------------------------------ input
    def observe(self, img: np.ndarray | None, *, now: float | None = None,
                round_end_confirmed: bool = False) -> ClockSample:
        """Fold one frame into the clock estimate."""
        if round_end_confirmed:
            self._ended = True
            self._last = ClockSample(ClockState.ENDED, 0.0, fraction=BAR_FILL_EMPTY,
                                     confidence=1.0, source="round_end_overlay",
                                     observed_at=now)
            return self._last

        if self._ended:
            # Sticky: an end observation is not undone by a later unreadable frame.
            self._last = ClockSample(ClockState.ENDED, 0.0, fraction=BAR_FILL_EMPTY,
                                     confidence=1.0, source="round_end_overlay",
                                     observed_at=now)
            return self._last

        reading = measure_bar_fill(img)
        if reading.ended_presentation:
            # The drained/warm bar is only a candidate. It is neither an end
            # confirmation nor a useful time estimate until a separate overlay
            # detector confirms the result screen.
            self._last = ClockSample(ClockState.UNKNOWN, None,
                                     fraction=reading.fill,
                                     confidence=reading.confidence,
                                     source=reading.source, observed_at=now)
            return self._last
        if reading.usable and not self._bar_is_stale(reading.fill, now):
            fill = reading.fill
            remaining = (fraction_to_remaining(fill, self.round_seconds)
                         if fill is not None else None)
            if remaining is None:
                # We know the fraction but not the round length, so the state is
                # measured-but-not-convertible: keep it MEASURED with no seconds.
                self._last = ClockSample(ClockState.MEASURED, None,
                                         fraction=fill,
                                         confidence=reading.confidence,
                                         source=reading.source, observed_at=now)
            else:
                self._last = ClockSample(ClockState.MEASURED, remaining,
                                         fraction=fill,
                                         confidence=reading.confidence,
                                         source=reading.source, observed_at=now)
            return self._last

        # The bar could not be read. Fall back to the elapsed-time estimate from a
        # configured round length, and never to zero.
        estimate = self._elapsed_estimate(now)
        if estimate is not None:
            self._last = ClockSample(ClockState.ESTIMATED, estimate,
                                     confidence=0.3, source="elapsed_estimate",
                                     observed_at=now)
            return self._last

        self._last = ClockSample(ClockState.UNKNOWN, None, confidence=0.0,
                                 source=reading.source, observed_at=now)
        return self._last

    def _bar_is_stale(self, fill: float | None, now: float | None) -> bool:
        """True when the mask keeps reading one unchanged fraction.

        A real countdown drains continuously, so its fraction changes every
        second or two. A reading that has not moved for BAR_STALE_SECONDS is a
        static layer being measured as if it were a bar. Callers get UNKNOWN,
        which makes the scheduler skip its time tests rather than believe a
        full round is left.

        `now=None` cannot measure a duration, so nothing is declared stale on
        absence of evidence.
        """
        if fill is None:
            return False
        if self._still_fill is None or abs(fill - self._still_fill) >= BAR_STALE_EPSILON:
            self._still_fill = fill
            self._still_since = now
            return False
        if now is None or self._still_since is None:
            return False
        return (now - self._still_since) >= BAR_STALE_SECONDS

    def _elapsed_estimate(self, now: float | None) -> float | None:
        """Seconds left per the configured length, or None once it is spent.

        This is a prior, not a measurement. When it runs out the honest answer is
        "unknown", because the game may still be running.
        """
        if self.round_seconds is None or self.round_seconds <= 0:
            return None
        base = self.started_at if self.started_at is not None else self._first_seen
        if base is None or now is None:
            return self.round_seconds
        left = self.round_seconds - max(0.0, now - base)
        return left if left > 0 else None

    # ----------------------------------------------------------------- output
    @property
    def last(self) -> ClockSample | None:
        return self._last

    def remaining_seconds(self) -> float | None:
        """Seconds of playable time, or None when they are not known.

        Never returns 0.0 for an unread clock: 0.0 is reserved for a confirmed
        round end, which is the only observation that justifies "start nothing".
        """
        if self._last is None:
            return None if self.round_seconds is None else self.round_seconds
        if self._last.state is ClockState.ENDED:
            return 0.0
        if self._last.state is ClockState.UNKNOWN:
            return None
        return self._last.remaining

    def bar_collapsed(self) -> bool:
        """True when the bar is corroborating a round end (not proof of one)."""
        return (self._last is not None
                and self._last.fraction is not None
                and self._last.fraction <= BAR_COLLAPSED_BELOW)


__all__ = [
    "ClockSample", "ClockState", "BarReading", "RoundClock",
    "measure_bar_fill", "fraction_to_remaining",
    "BAR_FILL_FULL", "BAR_FILL_EMPTY",
]
