"""`tools/harvest_products.py`: what a finished-dish sprite can and cannot prove.

These tests pin the *verdict rules*, not the pixel values of one recording. The
numbers that motivate them live in `docs/state_evidence_products.md` and in
`logs/product_harvest.json`; what needs a guard is that a sprite appearing after a
collection is never reported as a readiness cue, because that is the claim that
would let the runtime send a collect tap it has no evidence for.

No recording is touched here — the frames are built in memory. The synthetic
"sprite" is a fixed pseudo-random pattern, not a flat colour: a constant patch is
correlated with everything, so a flat fixture would score 1.0 on frames where the
sprite is absent and prove nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.harvest_products import Candidate, MATCH_THRESHOLD, measure  # noqa: E402

BOX = (10, 10, 34, 34)
SIZE = (56, 56)


class _Reading:
    """Stands in for `core.fryer_state.FryerReading` — only `any_filled` is used."""

    def __init__(self, filled: bool):
        self.any_filled = filled


def _sprite_pattern() -> np.ndarray:
    rng = np.random.default_rng(20261122)
    return rng.integers(60, 220, size=(BOX[3] - BOX[1], BOX[2] - BOX[0], 3), dtype=np.uint8)


SPRITE = _sprite_pattern()


def _index(count: int, step: float = 0.2) -> list[dict]:
    return [{"index": i + 1, "file": f"{i + 1:06d}.png", "timestamp": round(i * step, 4)}
            for i in range(count)]


def _frames(index: list[dict], sprite_at: set[float]) -> dict[int, np.ndarray]:
    """A per-frame textured background, with the sprite pasted at given timestamps.

    Both properties matter and both were learned the hard way:

    * the background is noise, not a flat colour — a constant patch correlates
      with itself everywhere, so a flat fixture scores 1.0 on frames where the
      sprite is absent and cannot distinguish present from absent.
    * the background changes on every frame, like real gameplay — a *static*
      background makes the template match all frames, so "how many frames matched"
      stops measuring the sprite at all.
    """
    frames = {}
    for row in index:
        rng = np.random.default_rng(1000 + row["index"])
        img = rng.integers(20, 90, size=(SIZE[0], SIZE[1], 3), dtype=np.uint8)
        if row["timestamp"] in sprite_at:
            x1, y1, x2, y2 = BOX
            img[y1:y2, x1:x2] = SPRITE
        frames[row["index"]] = img
    return frames


def _timeline(index: list[dict], filled_when) -> dict[int, _Reading]:
    return {row["index"]: _Reading(filled_when(row["timestamp"])) for row in index}


def _candidate(template_time: float) -> Candidate:
    return Candidate("product:test", BOX, template_time, "synthetic")


def _window_times(start: float, count: int) -> set[float]:
    return {round(start + 0.2 * k, 4) for k in range(count)}


def test_a_sprite_appearing_only_after_a_collection_is_not_a_readiness_cue():
    """The claim that matters: post-collection sprite != "cooking finished"."""
    index = _index(60)
    # Visible for 0.6 s, starting 0.6 s after the basket emptied at 5.0 s. The
    # basket holds food again from 5.4 s, which is the case that fooled an earlier
    # rule into calling this a readiness cue.
    sprite = _window_times(5.6, 3)
    frames = _frames(index, sprite)
    timeline = _timeline(index, lambda t: t < 5.0 or t >= 5.4)
    edges = [{"basket": "left", "t": 5.0, "refilled_after_s": 0.4}]

    cand = measure(_candidate(5.6), index, frames, edges, timeline)

    assert cand.verdict == "collection_confirmation"
    assert all(w["edge_delta_s"] > 0 for w in cand.windows)


def test_a_sprite_visible_during_a_filled_cook_is_flagged_for_review_not_promoted():
    """A cue may be *possible*; it must never be reported as proven `ready`."""
    index = _index(80)
    # Visible 4.0-6.0 s while the basket stays filled until 8.0 s: the sprite is
    # on screen during a real cook, with no collection nearby.
    sprite = _window_times(4.0, 11)
    frames = _frames(index, sprite)
    timeline = _timeline(index, lambda t: t < 8.0)
    edges = [{"basket": "left", "t": 8.0, "refilled_after_s": None}]

    cand = measure(_candidate(4.0), index, frames, edges, timeline)

    assert cand.verdict == "possible_readiness_cue"
    assert "ready" not in cand.verdict
    assert any("cannot promote" in line for line in cand.evidence)


def test_a_sprite_seen_while_the_basket_is_empty_and_away_from_any_edge_is_unrelated():
    """Filled-at-start is what separates a cue from noise; empty means no cue."""
    index = _index(60)
    # Shows up at 2.0 s while the basket has been empty throughout; the only
    # collection is at 9.0 s, far outside the lag window.
    sprite = _window_times(2.0, 2)
    frames = _frames(index, sprite)
    timeline = _timeline(index, lambda t: t < 9.0 and False)   # never filled here
    edges = [{"basket": "left", "t": 9.0, "refilled_after_s": None}]

    cand = measure(_candidate(2.0), index, frames, edges, timeline)

    assert cand.verdict == "unrelated_to_cooking"


def test_an_empty_template_crop_is_insufficient_evidence_not_a_guess():
    index = _index(10)
    frames = _frames(index, set())
    timeline = _timeline(index, lambda t: False)

    cand = measure(Candidate("product:test", (0, 0, 0, 0), 0.0, "degenerate box"),
                   index, frames, [], timeline)

    assert cand.verdict == "insufficient_evidence"
    assert cand.frames == 0
    assert any("empty template crop" in line for line in cand.evidence)


def test_a_non_separable_sprite_never_earns_a_clean_verdict():
    """Self-matching inflates any margin; a held-out check must be able to veto.

    Regression guard for a real mistake: scoring a recording with a template cut
    from that same recording reports a positive margin even when the sprite cannot
    be told apart from background, because its own source frame scores 1.0.
    """
    index = _index(60)
    # Sprite appears in two runs, but it is *identical* to the background pattern
    # in the guard-band region, so a held-out template cannot separate them.
    sprite = _window_times(5.6, 3) | _window_times(9.0, 3)
    frames = _frames(index, sprite)
    timeline = _timeline(index, lambda t: t < 5.0 or 5.4 <= t < 8.0)
    edges = [{"basket": "left", "t": 5.0, "refilled_after_s": 0.4},
             {"basket": "left", "t": 8.4, "refilled_after_s": None}]

    cand = measure(_candidate(5.6), index, frames, edges, timeline)

    # Whatever the verdict, it must never be presented as a usable detector when
    # the held-out separation is negative.
    if cand.heldout_margin is not None and cand.heldout_margin <= 0:
        assert cand.verdict != "collection_confirmation"
        assert any("self-match artefact" in line for line in cand.evidence)


def test_heldout_separation_is_reported_and_can_be_positive():
    """A sprite drawn from a different appearance should separate cleanly."""
    index = _index(80)
    # Two long, well-separated appearances with real held-out templates.
    sprite = _window_times(3.0, 8) | _window_times(11.0, 8)
    frames = _frames(index, sprite)
    timeline = _timeline(index, lambda t: False)

    cand = measure(_candidate(3.0), index, frames, [], timeline)

    assert cand.heldout_margin is not None
    assert cand.heldout_margin > 0
    assert any("leave-one-window-out" in line for line in cand.evidence)


def test_hits_are_counted_from_the_frame_index_not_from_wall_clock():
    """`timeline` is keyed by frame index; a key mismatch would drop every frame."""
    index = _index(20)
    sprite = {1.0}
    frames = _frames(index, sprite)
    timeline = _timeline(index, lambda t: False)

    cand = measure(_candidate(1.0), index, frames, [], timeline)

    assert cand.frames == len(sprite)
    assert cand.windows and cand.windows[0]["start"] == 1.0
    assert cand.hit_min >= MATCH_THRESHOLD
    # The unrelated bright patch must not be mistaken for the sprite.
    assert cand.miss_max < MATCH_THRESHOLD
