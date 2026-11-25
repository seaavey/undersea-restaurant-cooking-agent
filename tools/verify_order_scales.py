"""Re-measure the order-template scale budget against real saved frames.

Answers one question: does trimming an order template's `scales` change what the
order strip detects? Comparison is on *structure* (label, box, confidence) after
the same `_dedupe` + `_dedupe_same_food` chain the detector applies — "something
was still detected" is not equivalence.

Usage::

    .venv/bin/python tools/verify_order_scales.py
    .venv/bin/python tools/verify_order_scales.py --candidate 0.75
    .venv/bin/python tools/verify_order_scales.py --baseline 0.75,0.9,1.0,1.15,1.3

No device, no ticket. Reads `assets/` and `logs/` PNGs that are 1612x720.
Exits 0 when every candidate is byte-identical to the baseline, 1 otherwise —
so it can gate a scale change the same way a test would.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config import load_config
from core.layout_profile import LayoutProfile
from core.order_detector import _dedupe, _dedupe_same_food
from core.vision_engine import TemplateLibrary, VisionEngine

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = (0.75, 0.9, 1.0, 1.15, 1.3)
DEFAULT_CANDIDATES = {
    "0.75 only": (0.75,),
    "0.75+0.9": (0.75, 0.9),
}


def _scales_arg(text: str) -> tuple[float, ...]:
    try:
        return tuple(float(v) for v in text.split(",") if v.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a scale list: {text!r}") from exc


def _frames() -> list[tuple[Path, object]]:
    import cv2

    paths: list[Path] = []
    paths += sorted((ROOT / "assets" / "fixtures" / "real").glob("*.png"))
    paths += sorted((ROOT / "assets" / "reference" / "real_session").glob("*.png"))
    logs = ROOT / "logs"
    if logs.exists():
        paths += sorted(logs.rglob("*.png"))
    out = []
    for path in paths:
        img = cv2.imread(str(path))
        if img is None or img.shape[:2] != (720, 1612):
            continue
        out.append((path, img))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=_scales_arg, default=DEFAULT_BASELINE,
                        help="reference scale set (default: the pre-trim 5 scales)")
    parser.add_argument("--candidate", type=_scales_arg, action="append",
                        help="scale set to test against the baseline (repeatable)")
    args = parser.parse_args()

    candidates = {" ".join(str(s) for s in args.candidate): args.candidate} \
        if args.candidate else DEFAULT_CANDIDATES

    cfg = load_config(str(ROOT / "config.yaml")).data
    vision = cfg["vision"]
    library = TemplateLibrary(ROOT / vision["template_dir"], vision)
    engine = VisionEngine(library, vision)
    profile = LayoutProfile.load(ROOT / vision["profile_path"])
    roi = profile.scaled_roi("orders", 1612, 720)
    names = sorted(n for n in library.names() if n.startswith("order:"))
    if not names:
        print("no order:* templates — nothing to measure", file=sys.stderr)
        return 1

    frames = _frames()
    if not frames:
        print("no 1612x720 frames under assets/ or logs/", file=sys.stderr)
        return 1
    # Coverage, stated honestly: a frame with no order icon proves the scale set
    # does not *change* anything there, but it is not evidence about detection
    # quality. Report both so a 208-frame sweep is not read as 208 gameplay frames.
    ordering_frames = 0
    for _path, img in frames:
        hits = engine.detect_any(img, names, region=roi)
        if hits:
            ordering_frames += 1
    print(f"frames: {len(frames)} landscape 1612x720  templates: {len(names)}")
    print(f"        {ordering_frames} of them contain at least one order icon "
          f"(the rest are entry/lobby/overlay frames)")

    def run(img, scales: tuple[float, ...]):
        for name in names:
            library.templates[name].scales = scales
        hits = engine.detect_any(img, names, region=roi)
        hits = _dedupe(hits, center_frac=0.45)
        hits = _dedupe_same_food(hits, max_dx=16, max_dy=24, max_dy_frac=0.60)
        return sorted((h.label, h.box.as_tuple() if h.box else None, round(h.confidence, 4))
                      for h in hits)

    stats = {name: {"same": 0, "diff": 0} for name in candidates}
    examples: list[tuple[str, str, object, object]] = []
    for path, img in frames:
        base = run(img, args.baseline)
        for name, scales in candidates.items():
            got = run(img, scales)
            if got == base:
                stats[name]["same"] += 1
            else:
                stats[name]["diff"] += 1
                if len(examples) < 10:
                    examples.append((path.name, name, base, got))

    print(f"\nbaseline scales: {list(args.baseline)}")
    print(f"{'candidate':<20}{'identical':>10}{'different':>11}")
    for name, value in stats.items():
        print(f"{name:<20}{value['same']:>10}{value['diff']:>11}")

    for fname, name, base, got in examples:
        print(f"\nDIFF {fname} [{name}]")
        print(f"  baseline: {base}")
        print(f"  candidate: {got}")

    return 0 if all(v["diff"] == 0 for v in stats.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
