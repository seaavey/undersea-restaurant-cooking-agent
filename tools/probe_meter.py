"""Probe the order-card vertical meter across recorded frames.

Question: is the left-edge bar a countdown that drains over time? If the
filled fraction drops monotonically while the card stays put, it is the
deadline indicator and can drive urgency/deadline logic.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import numpy as np

from core.screen_capture import decode_png
from core.types import Box

FRAMES = sorted(Path("logs/capture/session").glob("*.png"))
CARDS = {
    "card_blue": Box(946, 148, 12, 120),
    "card_red": Box(1202, 158, 12, 110),
}


def overlay_box(img: np.ndarray, box: Box, out: Path, pad: int = 14, scale: int = 4) -> None:
    """Save a 4x zoom of the box plus surrounding context, with the box outlined."""
    x0, y0 = max(0, box.x - pad), max(0, box.y - pad)
    x1, y1 = min(img.shape[1], box.x2 + pad), min(img.shape[0], box.y2 + pad)
    crop = img[y0:y1, x0:x1].copy()
    cv2.rectangle(crop, (box.x - x0, box.y - y0), (box.x2 - x0, box.y2 - y0), (0, 0, 255), 1)
    big = cv2.resize(crop, (crop.shape[1] * scale, crop.shape[0] * scale),
                     interpolation=cv2.INTER_NEAREST)
    from core.screen_capture import encode_png
    out.write_bytes(encode_png(big))


def meter_fill(img: np.ndarray, box: Box, step: int = 2) -> dict:
    region = img[box.y:box.y2, box.x:box.x2]
    if region.size == 0:
        return {"filled": 0.0, "hsv_mean": None, "rows": 0}
    h = region.shape[0]
    # a row counts as "filled" when it has a saturated, non-white pixel
    hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
    mask = ((hsv[:, :, 1] > 90) & (hsv[:, :, 2] > 90)).any(axis=1)
    rows = [y for y in range(0, h, step) if mask[y]]
    filled = len(rows) * step / max(1, h)
    where = (min(rows), max(rows)) if rows else None
    mean = hsv[mask].mean(axis=0).flatten() if mask.any() else None
    return {"filled": round(float(filled), 3), "rows": where,
            "hue": None if mean is None else round(float(mean[0]), 1),
            "colours": int(mask.sum())}


Path("logs/meters").mkdir(exist_ok=True)
for frame_path in FRAMES:
    img = decode_png(frame_path.read_bytes())
    out = []
    for name, box in CARDS.items():
        info = meter_fill(img, box)
        out.append(f"{name}: fill={info['filled']} rows={info['rows']}")
        overlay_box(img, box, Path(f"logs/meters/{frame_path.stem}_{name}.png"))
    print(frame_path.name, " | ".join(out))
