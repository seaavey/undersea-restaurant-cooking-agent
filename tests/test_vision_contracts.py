"""Vision-engine contracts that already cost real debugging time.

The empty-names case is a performance guard, not a style preference: treating
`names=[]` as "every template" scanned the whole 1612x720 frame with all 16
templates on every detection (~2.4 s/frame on the i5-6200U).
"""

from __future__ import annotations

import numpy as np
import pytest

from core.types import Box
from core.vision_engine import TemplateLibrary, VisionEngine
from tests import synthetic


def engine(tmp_path) -> VisionEngine:
    return VisionEngine(synthetic.template_library(tmp_path),
                        defaults={"confidence_threshold": 0.8, "use_grayscale": True})


def test_empty_name_list_matches_nothing(tmp_path):
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger", "sushi"])
    assert eng.detect_any(img, []) == []


def test_none_means_every_template(tmp_path):
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger", "sushi"])
    assert eng.detect_any(img, None)


def test_unknown_name_is_skipped_not_substituted(tmp_path):
    """A missing prefix must never fall back to scanning other labels."""
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger"])
    assert eng.detect_any(img, ["station:nonexistent"]) == []


def test_exact_resolution_prevents_cross_label_matches(tmp_path):
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger"])
    hits = eng.detect_any(img, ["product:burger"])
    assert all(h.label == "product:burger" for h in hits)


def test_nan_scores_are_not_reported_as_matches(tmp_path):
    """A constant template makes matchTemplate emit NaN; it must not match."""
    eng = engine(tmp_path)
    img = np.full((60, 60, 3), 7, np.uint8)
    tpl = eng.library.templates["order:burger"]
    hits = eng.match_template(img, tpl, threshold=0.5)
    assert all(np.isfinite(h.confidence) for h in hits)


def test_confidence_is_clamped(tmp_path):
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger"])
    for hit in eng.detect_any(img, ["order:burger"]):
        assert 0.0 <= hit.confidence <= 1.0


# ------------------------------------------------------------------ profile
def test_missing_roi_scales_to_full_frame():
    from core.layout_profile import LayoutProfile

    profile = LayoutProfile(base_width=100, base_height=100)
    assert profile.scaled_roi("unconfigured", 640, 480).as_tuple() == Box(0, 0, 640, 480).as_tuple()
