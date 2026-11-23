#!/usr/bin/env python3
"""Harvest HUD digit templates (0-9) and ticket icon strictly from non-ticket counters.

All digit glyphs are cropped from top-bar coin/cash/storage counters in real
1612x720 frames so the top-right ticket balance slot (x=1378..1445) remains
completely held-out for evaluation.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TICKET_ICON_SPEC = (
    "assets/fixtures/real/lobby_01.png",
    (1338, 10, 42, 46),
)

# Each tuple: (digit, relative_source_image, (x, y, w, h) in 1612x720, counter_note)
HUD_DIGIT_SPECS: list[tuple[str, str, tuple[int, int, int, int], str]] = [
    ("0", "logs/capture/navigator/play09_state.png", (1142, 26, 10, 15), "coins 790"),
    ("1", "logs/capture/navigator/play09_state.png", (1252, 26, 9, 14), "cash 1011"),
    ("2", "logs/recordings/rec-20261122-124750/frames/000037.png", (1131, 26, 9, 14), "coins 725"),
    ("3", "logs/recordings/rec-20261122-124750/frames/000037.png", (1268, 26, 10, 15), "cash 133"),
    ("4", "assets/fixtures/real/lobby_01.png", (1251, 26, 10, 14), "cash 4405"),
    ("5", "logs/recordings/rec-20261122-124750/frames/000037.png", (1142, 26, 9, 15), "coins 725"),
    ("6", "assets/fixtures/real/lobby_01.png", (1120, 26, 9, 15), "coins 660"),
    ("7", "logs/capture/navigator/play09_state.png", (1120, 26, 9, 15), "coins 790"),
    ("8", "logs/capture/navigator/20261122-204811/001_event_menu_OPEN_UNDERSEA.png", (1250, 25, 10, 14), "temp storage 3800"),
    ("9", "logs/capture/navigator/play09_state.png", (1131, 26, 9, 15), "coins 790"),
]


def harvest(root: Path = ROOT, out_dir: Path | None = None, pad: int = 2) -> dict[str, Path]:
    """Crop HUD ticket icon and 0-9 digit templates with sidecar JSONs."""
    dest = out_dir or (root / "assets" / "templates" / "hud_digits")
    dest.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}

    icon_rel, (ix, iy, iw, ih) = TICKET_ICON_SPEC
    icon_src = root / icon_rel
    icon_img = cv2.imread(str(icon_src), cv2.IMREAD_COLOR)
    if icon_img is None:
        raise FileNotFoundError(f"missing source frame for ticket icon: {icon_src}")
    icon_crop = icon_img[iy:iy + ih, ix:ix + iw]
    icon_png = dest / "ticket_icon.png"
    cv2.imwrite(str(icon_png), icon_crop)
    icon_meta = {
        "name": "hud:ticket_icon",
        "source_image": icon_rel,
        "source_box": {"x": ix, "y": iy, "w": iw, "h": ih},
        "calibration_size": [int(icon_img.shape[1]), int(icon_img.shape[0])],
        "threshold": 0.85,
        "scales": [1.0],
        "max_instances": 1,
        "grayscale": True,
        "note": "Top-right HUD ticket icon on Undersea Restaurant entry page.",
    }
    (dest / "ticket_icon.json").write_text(json.dumps(icon_meta, indent=2) + "\n", encoding="utf-8")
    written["ticket_icon"] = icon_png

    cache: dict[str, object] = {icon_rel: icon_img}
    for digit, rel_path, (x, y, w, h), counter_note in HUD_DIGIT_SPECS:
        img = cache.get(rel_path)
        if img is None:
            src = root / rel_path
            img = cv2.imread(str(src), cv2.IMREAD_COLOR)
            if img is None:
                raise FileNotFoundError(f"missing source frame for digit {digit}: {src}")
            cache[rel_path] = img
        img_h, img_w = img.shape[:2]
        x0 = max(0, x - pad)
        y0 = max(0, y - pad)
        x1 = min(img_w, x + w + pad)
        y1 = min(img_h, y + h + pad)
        crop = img[y0:y1, x0:x1]
        png_path = dest / f"{digit}.png"
        cv2.imwrite(str(png_path), crop)
        meta = {
            "name": f"hud:digit_{digit}",
            "digit": digit,
            "source_image": rel_path,
            "source_box": {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0},
            "calibration_size": [int(img_w), int(img_h)],
            "threshold": 0.70,
            "scales": [1.0],
            "grayscale": True,
            "note": f"held-out non-ticket HUD glyph ({counter_note})",
        }
        (dest / f"{digit}.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        written[digit] = png_path

    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Harvest held-out HUD digit templates (0-9) and ticket icon")
    ap.add_argument("--out", default=str(ROOT / "assets" / "templates" / "hud_digits"))
    args = ap.parse_args(argv)
    written = harvest(root=ROOT, out_dir=Path(args.out))
    print(f"harvested {len(written)} HUD templates into {args.out}: {sorted(written)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
