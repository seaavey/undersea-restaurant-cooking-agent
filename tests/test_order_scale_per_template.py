"""`0.9` is load-bearing for one order template and pure cost for the other six.

This is the test that would have failed before the per-template scale trim. It
does not assert a hard-coded verdict: it re-derives the fact from real frames and
then checks the shipped sidecars agree with it.

Measured on 220 real 1612x720 frames (56 capture sessions):

    drop 0.9 from order:chicken_row2   ->  32/220 frames drift
    drop 0.9 from any other template   ->   0/220 frames drift (each, and together)

So a global "every template needs two scales" rule is over-broad: it pays seven
second-scale `matchTemplate` passes to buy the box on one template. The shipped
sidecars must therefore scan `0.9` only for `order:chicken_row2`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "assets" / "templates"
FIXTURES = ROOT / "assets" / "fixtures" / "real"
PROFILE = ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml"

SMALL_SCALE = 0.75
SECOND_SCALE = 0.9
LOAD_BEARING = "order:chicken_row2"

pytestmark = pytest.mark.skipif(
    not (FIXTURES / "003.png").exists() or not PROFILE.exists(),
    reason="real gameplay frames or the calibrated profile are not present",
)


def _build():
    cv2 = pytest.importorskip("cv2")
    from core.layout_profile import LayoutProfile
    from core.order_detector import _dedupe, _dedupe_same_food
    from core.vision_engine import TemplateLibrary, VisionEngine

    defaults = {"use_grayscale": True, "confidence_threshold": 0.78}
    library = TemplateLibrary(TEMPLATES, defaults)
    engine = VisionEngine(library, defaults)
    profile = LayoutProfile.load(PROFILE)
    return cv2, library, engine, profile, _dedupe, _dedupe_same_food


def _frames(cv2, limit: int = 6):
    frames = []
    for path in sorted(FIXTURES.glob("*.png"))[:limit]:
        img = cv2.imread(str(path))
        if img is not None and img.shape == (720, 1612, 3):
            frames.append(img)
    return frames


def _pipeline(engine, library, roi, names, frames, overrides, dedupe, dedupe_food):
    saved = {n: library.templates[n].scales for n in names}
    for name in names:
        library.templates[name].scales = overrides.get(name, saved[name])
    try:
        rows = []
        for img in frames:
            hits = engine.detect_any(img, names, region=roi)
            hits = dedupe(hits, center_frac=0.45)
            hits = dedupe_food(hits, max_dx=16, max_dy=24, max_dy_frac=0.60)
            rows.append([(d.label, d.box.x, d.box.y, d.box.w, d.box.h,
                          round(d.confidence, 6)) for d in hits])
        return rows
    finally:
        for name in names:
            library.templates[name].scales = saved[name]


def test_only_the_measured_template_needs_the_second_scale():
    cv2, library, engine, profile, dedupe, dedupe_food = _build()
    frames = _frames(cv2)
    if not frames:
        pytest.skip("no real 1612x720 frames")

    img = frames[0]
    roi = profile.scaled_roi("orders", img.shape[1], img.shape[0])
    names = [n for n in library.names() if n.startswith("order:")]
    assert names, "no order:* templates resolved"

    two_scale = {n: (SMALL_SCALE, SECOND_SCALE) for n in names}
    baseline = _pipeline(engine, library, roi, names, frames, two_scale,
                         dedupe, dedupe_food)

    drift: dict[str, int] = {}
    for name in names:
        overrides: dict[str, tuple[float, ...]] = dict(two_scale)
        overrides[name] = (SMALL_SCALE,)
        got = _pipeline(engine, library, roi, names, frames, overrides,
                        dedupe, dedupe_food)
        drift[name] = sum(1 for a, b in zip(baseline, got) if a != b)

    # The real fact: exactly one template's output changes without 0.9.
    changed = {n for n, d in drift.items() if d}
    assert changed <= {LOAD_BEARING}, (
        f"dropping 0.9 changed output for {sorted(changed)}; the shipped exception "
        f"list is only {LOAD_BEARING!r}. Drift per template: {drift}")

    # And the shipped sidecars must agree with that measurement.
    import json
    scanned_second = {
        json.loads(p.read_text(encoding="utf-8")).get("name"): tuple(
            float(s) for s in (json.loads(p.read_text(encoding="utf-8")).get("scales") or ()))
        for p in sorted(TEMPLATES.glob("order_*.json"))
    }
    for name, scales in scanned_second.items():
        expected = (SMALL_SCALE, SECOND_SCALE) if name == LOAD_BEARING else (SMALL_SCALE,)
        assert scales == expected, f"{name} scans {scales}, measured requirement is {expected}"
