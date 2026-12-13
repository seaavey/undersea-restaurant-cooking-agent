"""Harvest menu-food templates from the user's menu screenshots.

Two captures of the same "cookie list" menu are used:
  * clip_20261122_000622_2.png (875x180) - first scroll position
  * clip_20261122_000629_3.png (861x202) - second scroll position (Ayam Goreng visible)

Pixels are colour-quantised (8 colours/axis) and the most common background is
made transparent, so the crops are still useful if the real order icon is
rendered on a different background. Source metadata (which capture and which
box) is written next to each template so nothing is untraceable.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import numpy as np

from core.screen_capture import decode_png, encode_png

# Source screenshots are local, gitignored captures: pass them on the command
# line (or set CAPTURE_DIR) instead of hardcoding a path.
CAPTURE_DIR = Path(os.environ.get("CAPTURE_DIR", "."))
ROW1 = CAPTURE_DIR / "clip_20261122_000622_2.png"
ROW2 = CAPTURE_DIR / "clip_20261122_000629_3.png"

# (template name, source image, illustration box (x1,y1,x2,y2), label from the menu)
SPRITES = [
    ("order:burger",       ROW1, (52, 24, 121, 88),  "Burger"),
    ("order:soda",         ROW1, (242, 29, 292, 88), "Soda"),
    ("order:pizza",        ROW1, (410, 30, 488, 84), "Piza"),
    ("order:icecream",     ROW1, (609, 22, 653, 94), "Es Krim"),
    ("order:fries",        ROW1, (777, 23, 849, 86), "Kentang Goreng"),
    ("order:fries_row2",   ROW2, (539, 55, 618, 117), "Kentang Goreng"),
    ("order:chicken_row2", ROW2, (727, 57, 801, 113), "Ayam Goreng"),
]

ALIASES = {
    "order:burger": ["burger"],
    "order:soda": ["soda", "drink", "cola"],
    "order:pizza": ["pizza", "piza"],
    "order:icecream": ["icecream", "ice_cream", "es_krim", "dessert"],
    "order:fries": ["fries", "kentang", "kentang_goreng", "french_fries"],
}


def quantise_bg(bgra: np.ndarray, colours: int = 8) -> np.ndarray:
    """Make the dominant (menu-background) colour transparent."""
    rgb = bgra[:, :, :3]
    q = (rgb // max(1, 256 // colours)) * max(1, 256 // colours)
    flat = q.reshape(-1, 3)
    uniq, counts = np.unique(flat, axis=0, return_counts=True)
    bg = uniq[int(np.argmax(counts))]
    dist = np.abs(rgb.astype(np.int16) - bg.astype(np.int16)).sum(axis=2)
    alpha = np.where(dist <= 24, 0, 255).astype(np.uint8)
    out = np.dstack([rgb, alpha])
    return out


def main() -> int:
    out = Path("assets/templates")
    out.mkdir(parents=True, exist_ok=True)
    made = []
    for name, src, box, label in SPRITES:
        img = decode_png(src.read_bytes())
        x1, y1, x2, y2 = box
        crop = img[y1:y2, x1:x2]
        if crop.size == 0:
            print("  ! empty crop", name, box)
            continue
        raw_path = out / f"{name.replace(':', '_')}_raw.png"
        raw_path.write_bytes(encode_png(crop))
        bgra = quantise_bg(cv2.cvtColor(crop, cv2.COLOR_BGR2BGRA))
        alpha_path = out / f"{name.replace(':', '_')}.png"
        alpha_path.write_bytes(encode_png(bgra))

        strip_bg = bgra[bgra[:, :, 3] > 0][:, :3] if (bgra[:, :, 3] > 0).any() else bgra.reshape(-1, 4)[:, :3]
        (out / f"{alpha_path.stem}.json").write_text(json.dumps({
            "name": name,
            "kind": "order_icon",
            "label": label,
            "aliases": ALIASES.get(name, [name.split(":", 1)[1]]),
            "source_image": str(src),
            "source_box": {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1},
            "raw_template": raw_path.name,
            "threshold": 0.70,
            "scales": [0.75, 0.9, 1.0, 1.15, 1.3],
            "max_instances": 4,
            "mean_bgr": [round(float(v), 1) for v in strip_bg.mean(axis=0)],
        }, indent=2), encoding="utf-8")
        made.append((name, alpha_path.name, (x2 - x1, y2 - y1)))
    print(f"harvested {len(made)} menu templates")
    for row in made:
        print("  ", row)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
