"""Geometric probe: locate the order-card meter precisely on real frames.

For each frame and each card area, it looks for vertical strips of green fill
and reports, per strip, the x range and the full vertical extent. This decides
whether the meter really is bottom-anchored over the card's height and gives
calibration numbers for the profile anchors.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import numpy as np

from core.screen_capture import decode_png

GREEN = np.array([30, 208, 79], np.int16)       # sampled from the real frame
# (x0, x1, y0, y1) around each order card on the 1612x720 real frame
CARDS = {"left": (900, 1010, 75, 330), "right": (1150, 1250, 90, 330)}


def find_strips(img: np.ndarray, area: tuple[int, int, int, int]) -> list[dict]:
    x0, x1, y0, y1 = area
    crop = img[y0:y1, x0:x1].astype(np.int16)
    mask = np.abs(crop - GREEN).sum(axis=2) <= 300
    if not mask.any():
        return []
    cols = mask.sum(axis=0)
    hot = cols >= max(2, int(0.5 * cols.max()))
    strips = []
    start = None
    for i, h in enumerate(hot):
        if h and start is None:
            start = i
        elif not h and start is not None:
            strips.append((start, i - 1))
            start = None
    if start is not None:
        strips.append((start, len(hot) - 1))
    out = []
    for s, e in strips:
        sub = mask[:, s:e + 1]
        rows = np.flatnonzero(sub.any(axis=1))
        if rows.size == 0:
            continue
        out.append({
            "x": [x0 + s, x0 + e],
            "y": [y0 + int(rows.min()), y0 + int(rows.max())],
            "h": int(rows.max() - rows.min() + 1),
            "px": int(sub.sum()),
        })
    return out


rows = []
for frame_path in sorted(Path("logs/capture/session").glob("*.png")):
    img = decode_png(frame_path.read_bytes())
    entry = {"frame": frame_path.name}
    for name, area in CARDS.items():
        entry[name] = find_strips(img, area)
    rows.append(entry)
    print(json.dumps(entry))
Path("logs/meter_geometry.json").write_text(json.dumps(rows, indent=2))
