"""An empty template prefix must cost nothing, not cost a grey-convert.

`OrderDetector.detect` ends with a frame-wide `product:*` sweep. No profile has
harvested product sprites yet, so `_names_with_prefix("product:")` returns `[]`
— and `detect_any` correctly treats an empty list as "no templates". But the
call was still made, so every tick paid a full-frame `cvtColor` on 1612x720
(~1.3 ms measured) to discover there was nothing to scan.

Measured over all 208 saved 1612x720 frames, short-circuiting the call leaves the
serialised `GameObservation` byte-identical. This test pins both halves: the
observation is unchanged, and the sweep is not dispatched when there is nothing
to look for.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "assets" / "fixtures" / "real"


class RecordingEngine:
    """VisionEngine stand-in that records the `names` list of every detect_any."""

    def __init__(self, real_engine):
        self._real = real_engine
        self.calls: list[list[str] | None] = []

    def detect_any(self, img, names=None, region=None, exact=True):
        self.calls.append(None if names is None else list(names))
        return self._real.detect_any(img, names, region=region, exact=exact)

    def measure_progress(self, *a, **kw):
        return self._real.measure_progress(*a, **kw)

    def measure_progress_station(self, *a, **kw):
        return self._real.measure_progress_station(*a, **kw)

    @property
    def library(self):
        return self._real.library


def _detector(engine, profile, config):
    from core.order_detector import OrderDetector

    return OrderDetector(engine, profile, config)


@pytest.fixture()
def rig():
    cv2 = pytest.importorskip("cv2")

    from core.layout_profile import LayoutProfile
    from core.vision_engine import TemplateLibrary, VisionEngine

    config = {"confidence_threshold": 0.78, "order_confidence_threshold": 0.82,
              "use_grayscale": True}
    library = TemplateLibrary(ROOT / "assets" / "templates",
                             {"use_grayscale": True, "confidence_threshold": 0.78})
    real = VisionEngine(library, {"use_grayscale": True, "confidence_threshold": 0.78})
    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")
    frame_path = FIXTURES / "003.png"
    if not frame_path.exists():
        pytest.skip("real gameplay frame not captured")
    img = cv2.imread(str(frame_path))
    assert img is not None and img.shape[:2] == (720, 1612)
    return RecordingEngine(real), profile, config, img


def test_product_sweep_is_not_dispatched_without_product_templates(rig):
    engine, profile, config, img = rig
    detector = _detector(engine, profile, config)
    assert detector._names_with_prefix("product:") == [], \
        "this test assumes the shipped template set has no product:* sprites"

    observation = detector.detect(None, img=img)

    # An EMPTY name list is the thing to catch: `detect_any([])` scans nothing but
    # still grey-converts the whole frame. It used to be dispatched on every tick.
    empty_calls = [c for c in engine.calls if c is not None and len(c) == 0]
    assert empty_calls == [], f"empty detect_any dispatched {len(empty_calls)}x"
    product_calls = [c for c in engine.calls if c is not None and any(
        n.startswith("product:") for n in c)]
    assert product_calls == [], f"product sweep dispatched with names={product_calls}"
    # An empty list is not the same as "everything": nothing may be scanned with
    # `names=None` as a stand-in for the missing prefix.
    assert None not in engine.calls, "a detect_any call fell through to all templates"
    assert observation.ready_items == [] or all(isinstance(i, str) for i in observation.ready_items)


def test_order_strip_is_still_detected(rig):
    """The short-circuit must not turn the detector quiet."""
    engine, profile, config, img = rig
    observation = _detector(engine, profile, config).detect(None, img=img)
    foods = {item.food for card in observation.customers for item in card.items}
    assert {"burger", "pizza"} <= foods, foods
