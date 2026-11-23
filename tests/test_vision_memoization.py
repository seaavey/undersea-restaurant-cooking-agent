"""Vision throughput work must not change a single detection.

Two optimizations were applied to the matcher:

1. `detect_any` crops and grey-converts the ROI once per call instead of once
   per template (`cvtColor` on a 1142x260 ROI is ~1.9 ms, paid 25x per frame).
2. Scaled template copies are resized once and cached on the Template instead of
   being re-resized on every `match_template` call.

Both are memoizations, so the contract is exact: identical detections, identical
boxes, identical confidences, identical order. These tests compare the whole
result set, not just "something was found", because a subtle off-by-one in the
crop offset would still produce plausible-looking hits.
"""

from __future__ import annotations

import numpy as np
import pytest

from core.types import Box
from core.vision_engine import VisionEngine
from tests import synthetic


def _fingerprint(detections) -> list[tuple]:
    """Everything a downstream consumer can observe about a detection."""
    return [
        (d.label, round(d.confidence, 6),
         (d.box.x, d.box.y, d.box.w, d.box.h) if d.box else None,
         d.point.as_tuple() if d.point else None)
        for d in detections
    ]


def _engine(tmp_path, **overrides) -> VisionEngine:
    from tests.vision_helper import make_engine

    return make_engine(tmp_path, **overrides)


def test_region_scan_matches_per_template_scans(tmp_path):
    """`detect_any(region=...)` must equal N independent `detect(region=...)` calls."""
    engine = _engine(tmp_path)
    img = synthetic.frame(customers=["burger", "sushi"])
    names = engine.library.names()
    region = Box(0, 0, img.shape[1], img.shape[0])

    batched = engine.detect_any(img, names, region=region)
    separate: list = []
    for name in names:
        separate.extend(engine.detect(img, name, region=region))

    assert _fingerprint(batched) == _fingerprint(separate)


def test_prepared_region_keeps_absolute_coordinates(tmp_path):
    """The one-crop path must still report boxes in FRAME space, not crop space."""
    engine = _engine(tmp_path)
    img = synthetic.frame(customers=["burger"])
    # The synthetic order sprite sits at y=420; the region must actually contain
    # it, or the test would assert nothing while looking green.
    region = Box(40, 380, 400, 140)

    hits = engine.detect_any(img, ["order:burger"], region=region)
    reference = engine.detect(img, "order:burger", region=region)

    assert _fingerprint(hits) == _fingerprint(reference)
    assert hits, "the synthetic sprite must be found inside this region"
    for det in hits:
        assert det.box is not None
        assert det.box.x >= region.x and det.box.y >= region.y


def test_empty_region_returns_no_detections_instead_of_raising(tmp_path):
    engine = _engine(tmp_path)
    img = synthetic.frame(customers=["burger"])
    empty = Box(img.shape[1] + 50, img.shape[0] + 50, 10, 10)
    assert engine.detect_any(img, engine.library.names(), region=empty) == []


def test_colour_mode_still_works_without_the_gray_shortcut(tmp_path):
    """`use_grayscale: false` must not take the pre-converted path."""
    engine = _engine(tmp_path, use_grayscale=False)
    img = synthetic.frame(customers=["burger"])
    region = Box(0, 0, img.shape[1], img.shape[0])

    batched = engine.detect_any(img, ["order:burger"], region=region)
    separate = engine.detect(img, "order:burger", region=region)

    assert _fingerprint(batched) == _fingerprint(separate)


def test_scaled_template_cache_is_keyed_by_scale_and_is_stable(tmp_path):
    engine = _engine(tmp_path, multiscale=[0.9, 1.0, 1.1])
    template = engine.library.templates["order:burger"]

    first = template.scaled_image(0.9, 1)
    again = template.scaled_image(0.9, 1)
    other = template.scaled_image(1.1, 1)

    assert first is again, "a resize must be reused, not recomputed"
    assert first.shape != other.shape
    assert first.dtype == template.image.dtype


def test_scale_one_returns_the_original_template_array(tmp_path):
    engine = _engine(tmp_path)
    template = engine.library.templates["order:burger"]
    assert template.scaled_image(1.0, 1) is template.image


def test_cached_scaling_does_not_change_multiscale_detections(tmp_path):
    """Caching a resize must not change which scales match or their scores."""
    engine = _engine(tmp_path, multiscale=[0.9, 1.0, 1.1])
    img = synthetic.frame(customers=["burger"], noise=25, seed=11)
    region = Box(0, 0, img.shape[1], img.shape[0])

    first_run = _fingerprint(engine.detect(img, "order:burger", region=region))
    second_run = _fingerprint(engine.detect(img, "order:burger", region=region))

    assert first_run == second_run, "a warm cache must produce identical results"
    assert first_run, "the sprite must still be detected at one of the scales"


def test_temporal_tracker_behaviour_is_unchanged_by_the_cache(tmp_path):
    engine = _engine(tmp_path)
    img = synthetic.frame(customers=["burger"])
    region = Box(0, 0, img.shape[1], img.shape[0])
    baseline = _fingerprint(engine.detect_any(img, ["order:burger"], region=region))
    for _ in range(3):
        assert _fingerprint(engine.detect_any(img, ["order:burger"], region=region)) == baseline
