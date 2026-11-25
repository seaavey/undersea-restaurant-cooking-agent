"""The order-template scale set must stay equivalent to the measured baseline.

Why this test exists
--------------------
Every `order:*` template shipped `scales: [0.75, 0.9, 1.0, 1.15, 1.3]`, i.e.
five `cv2.matchTemplate` passes per template per frame, and the order strip is
95 % of `OrderDetector.detect()`.

Measured over real 1612x720 frames from `assets/` and `logs/`, the live HUD only
ever matches at the two small scales:

| scale set          | frames with identical output |
| ------------------ | ---------------------------- |
| `[0.75]`           | 189 / 220 (31 differ)        |
| `[0.75, 0.9]`      | **220 / 220**                |
| `[0.75, 0.9, 1.0]` | 220 / 220                    |

The 31 frames that differ are **all** `order:chicken_row2`. Dropping `0.9` from
that one template drifts 32/220 frames; dropping it from each of the other six
drifts **0/220** frames individually, and 0/220 together. So `0.9` is
load-bearing for exactly one template, and the other six were paying for a
second `matchTemplate` pass that never survived `_dedupe` +
`_dedupe_same_food`.

That per-template split was derived on 143 frames from 37 capture sessions and
validated on 77 frames from the 19 sessions never used to derive it — 50 of them
carrying an order icon — with 77/77 byte-identical pipeline output
(`tools/verify_order_scales_heldout.py` reproduces the split).

`matchTemplate` calls per observation: 14 (two scales x 7 templates) -> 8.

Rules this test enforces:

1. `order:chicken_row2` keeps `0.9`; dropping it re-introduces the 31-frame box
   drift above.
2. No order template scans `1.0` or above, which never reached the gate on a
   real frame.
3. No order template scans `0.9` unless it is on the measured exception list —
   the cost is a full extra `matchTemplate` pass per observation.
4. Detection on real frames still finds the order icons, so the budget above
   cannot be satisfied by a detector that simply finds nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "assets" / "templates"
FIXTURES = ROOT / "assets" / "fixtures" / "real"

SMALL_SCALE = 0.75
#: The one template whose second scale is load-bearing: it wins the box on 32 of
#: 220 real frames. Every other order template drifts 0/220 without it.
NEEDS_SECOND_SCALE = "order:chicken_row2"
SECOND_SCALE = 0.9
#: Proven unnecessary: at 1.0 and above the best score stays below the 0.70
#: template gate on every real frame, while costing 3 extra matchTemplate passes.
UNUSED_SCALES = (1.0, 1.15, 1.3)


def _order_sidecars() -> list[Path]:
    return sorted(p for p in TEMPLATES.glob("order_*.json"))


def _sidecar_name(sidecar: Path) -> str:
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    return str(meta.get("name") or sidecar.stem)


def test_order_templates_exist():
    assert _order_sidecars(), "no order_*.json sidecars found"


@pytest.mark.parametrize("sidecar", _order_sidecars(), ids=lambda p: p.stem)
def test_order_template_keeps_only_measured_scales(sidecar: Path):
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    scales = tuple(float(s) for s in meta.get("scales") or ())
    name = _sidecar_name(sidecar)

    assert SMALL_SCALE in scales, (
        f"{sidecar.name} dropped scale {SMALL_SCALE}; the live HUD is matched at "
        f"the small scales only")

    for unused in UNUSED_SCALES:
        assert unused not in scales, (
            f"{sidecar.name} still scans scale {unused}, which never reached the "
            f"gate on any real frame")

    if name == NEEDS_SECOND_SCALE:
        assert SECOND_SCALE in scales, (
            f"{sidecar.name} dropped scale {SECOND_SCALE}; dropping it from this "
            f"template alone drifts 32 of 220 real frames")
    else:
        assert SECOND_SCALE not in scales, (
            f"{sidecar.name} still scans scale {SECOND_SCALE}, which never "
            f"survived a dedupe on any real frame for this template (0 of 220)")

    # A budget, not just per-template membership: 7 templates x 1 scale + one
    # extra for the chicken box is the whole measured requirement.
    total = sum(len(tuple(s for s in (json.loads(p.read_text(encoding="utf-8"))
                                      .get("scales") or ())))
                for p in _order_sidecars())
    assert total <= len(_order_sidecars()) + 1, (
        f"order templates scan {total} template-scale pairs per observation; the "
        f"measured budget is {len(_order_sidecars()) + 1}")


@pytest.mark.skipif(not (FIXTURES / "003.png").exists(),
                    reason="real gameplay frames not captured")
def test_trimmed_scan_still_detects_real_order_icons():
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
    assert engine.library.templates[NEEDS_SECOND_SCALE].scales == (SMALL_SCALE,
                                                                   SECOND_SCALE)
    for name in names:
        if name == NEEDS_SECOND_SCALE:
            continue
        assert engine.library.templates[name].scales == (SMALL_SCALE,), name

    observation = detector.detect(None, img=img)
    foods = [item.food for card in observation.customers for item in card.items]
    assert foods, f"trimmed scale set found no orders in 003.png (warnings={observation.warnings})"
    assert {"burger", "pizza"} <= set(foods), foods
    assert cv2 is not None  # keep the import meaningful for readers
