"""The order-template scale set must stay equivalent to the measured baseline.

Why this test exists
--------------------
Every `order:*` template shipped `scales: [0.75, 0.9, 1.0, 1.15, 1.3]`, i.e.
five `cv2.matchTemplate` passes per template per frame, and the order strip is
95 % of `OrderDetector.detect()` (~104 ms of ~110 ms measured on 1612x720).

Measured over 208 real landscape frames from `assets/` and `logs/`, the live HUD
only ever matches at the two small scales:

| scale set         | frames with identical output |
| ----------------- | ---------------------------- |
| `[0.75]`          | 177 / 208 (31 differ)        |
| `[0.75, 0.9]`     | **208 / 208**                |
| `[0.75, 0.9, 1.0]`| 208 / 208                    |

So `0.9` is load-bearing (it wins the `chicken_row2` box) and the three large
scales are pure cost. The shipped value is now `[0.75, 0.9]`.

Two rules this test enforces:

1. Every order template keeps the two scales the measurement proved necessary —
   a later "trim inlining" that drops `0.9` re-introduces 31-frame box drift.
2. Detection on real frames still finds the order icons, so the equivalence
   above cannot be satisfied by a detector that simply finds nothing.

The equivalence itself is re-measurable with
`tools/verify_order_scales.py`; the full 208-frame sweep is too slow for the
unit suite, so here it is pinned on the committed real frames.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "assets" / "templates"
FIXTURES = ROOT / "assets" / "fixtures" / "real"

#: Proven necessary by the 208-frame sweep — neither may be dropped.
REQUIRED_SCALES = (0.75, 0.9)
#: Proven unnecessary: at 1.0 and above the best score stays below the 0.70
#: template gate on every real frame, while costing 3 extra matchTemplate passes.
UNUSED_SCALES = (1.0, 1.15, 1.3)


def _order_sidecars() -> list[Path]:
    return sorted(p for p in TEMPLATES.glob("order_*.json"))


def test_order_templates_exist():
    assert _order_sidecars(), "no order_*.json sidecars found"


@pytest.mark.parametrize("sidecar", _order_sidecars(), ids=lambda p: p.stem)
def test_order_template_keeps_only_measured_scales(sidecar: Path):
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    scales = tuple(float(s) for s in meta.get("scales") or ())
    for required in REQUIRED_SCALES:
        assert required in scales, (
            f"{sidecar.name} dropped scale {required}; the 208-frame sweep showed "
            f"31 frames change box when 0.9 is removed")
    for unused in UNUSED_SCALES:
        assert unused not in scales, (
            f"{sidecar.name} still scans scale {unused}, which never reached the "
            f"gate on any real frame")


@pytest.mark.skipif(not (FIXTURES / "003.png").exists(),
                    reason="real gameplay frames not captured")
def test_two_scale_scan_still_detects_real_order_icons():
    """The trimmed scale set must still read the cards in a real frame."""
    cv2 = pytest.importorskip("cv2")

    from core.layout_profile import LayoutProfile
    from core.order_detector import OrderDetector
    from core.screen_capture import decode_png
    from core.vision_engine import TemplateLibrary, VisionEngine

    profile_path = ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml"
    if not profile_path.exists():
        pytest.skip("calibrated profile missing")
    defaults = {"use_grayscale": True, "confidence_threshold": 0.78}
    engine = VisionEngine(TemplateLibrary(TEMPLATES, defaults), defaults)
    profile = LayoutProfile.load(profile_path)
    detector = OrderDetector(engine, profile, defaults)

    img = decode_png((FIXTURES / "003.png").read_bytes())
    assert img.shape[:2] == (720, 1612)

    names = detector._names_with_prefix("order:")
    assert names, "no order:* templates resolved"
    for name in names:
        template = engine.library.templates[name]
        assert template.scales == REQUIRED_SCALES, (name, template.scales)

    observation = detector.detect(None, img=img)
    foods = [item.food for card in observation.customers for item in card.items]
    assert foods, f"trimmed scale set found no orders in 003.png (warnings={observation.warnings})"
    assert {"burger", "pizza"} <= set(foods), foods
    assert cv2 is not None  # keep the import meaningful for readers
