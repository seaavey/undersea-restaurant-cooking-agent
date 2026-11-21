"""Countdown detection for cooking stations ("almost done" gate).

The user's rule: a machine shows a countdown of roughly 3 seconds before the
product is ready; that is the moment a tap is allowed. Reading tiny digits in
a live game is fragile, so this module offers two independent signals and the
scheduler may use whichever is calibrated:

1. `digit_countdown` - template matching against `assets/templates/digits/*`
   on the station's timer ROI (needs digit templates for 0-9, harvested from
   real frames; each template's `name` is literally the digit).
2. `ProgressDrain` - temporal tracking. When a station's progress bar starts
   falling (or the station turns from `busy` to `ready`), the countdown is
   near zero. This needs no OCR and is what the state machine uses today.

Nothing here guesses a geometry: a timer ROI must come from the layout
profile (`timer:<station>` anchor).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import cv2
import numpy as np

from .layout_profile import LayoutProfile
from .types import Box, Detection
from .vision_engine import VisionEngine


@dataclass
class CountdownReading:
    seconds: int | None
    confidence: float
    box: Box | None = None
    source: str = "none"

    @property
    def nearly_done(self) -> bool:
        return self.seconds is not None and self.confidence >= 0.6

    def as_dict(self) -> dict:
        return {"seconds": self.seconds, "confidence": round(self.confidence, 3),
                "box": self.box.as_dict() if self.box else None, "source": self.source}


def _digit_library(path: str | Path = "assets/templates/digits") -> dict[str, np.ndarray]:
    """Load digit templates keyed by their sidecar `name` (the digit itself)."""
    out: dict[str, np.ndarray] = {}
    root = Path(path)
    if not root.exists():
        return out
    for png in sorted(root.glob("*.png")):
        label = png.stem
        sidecar = png.with_suffix(".json")
        if sidecar.exists():
            try:
                label = str(json.loads(sidecar.read_text()).get("name", label))
            except (OSError, ValueError):
                pass
        img = cv2.imread(str(png), cv2.IMREAD_GRAYSCALE)
        if img is not None and label.isdigit():
            out[label] = img
    return out


def digit_countdown(engine: VisionEngine, img: np.ndarray, roi: Box,
                    digits: dict[str, np.ndarray] | None = None) -> CountdownReading:
    """Read a 1-2 digit countdown inside `roi`.

    Digits are matched with the same multiscale engine used elsewhere, then
    ordered left-to-right and concatenated. Returns `seconds=None` when fewer
    than one digit is found with adequate confidence - the caller must then
    fall back to temporal progress tracking rather than assume readiness.
    """
    digits = digits if digits is not None else _digit_library()
    if not digits or roi.w <= 0 or roi.h <= 0:
        return CountdownReading(None, 0.0, roi)
    crop = img[max(0, roi.y):roi.y2, max(0, roi.x):roi.x2]
    if crop.size == 0:
        return CountdownReading(None, 0.0, roi)
    hits: list[Detection] = []
    for label in digits:
        for det in engine.detect(crop, label):
            if det.confidence >= 0.6:
                hits.append(Detection(box=det.box, confidence=det.confidence, name=label,
                                      point=det.point))
    if not hits:
        return CountdownReading(None, 0.0, roi)
    # keep at most two digits, left to right, and drop duplicates on the same spot
    hits.sort(key=lambda d: d.box.x)
    picked: list[Detection] = []
    for det in hits:
        if picked and abs(det.box.center.x - picked[-1].box.center.x) < det.box.w * 0.5:
            if det.confidence > picked[-1].confidence:
                picked[-1] = det
            continue
        picked.append(det)
        if len(picked) == 2:
            break
    text = "".join(d.name for d in picked)
    if not text.isdigit():
        return CountdownReading(None, 0.0, roi)
    conf = float(sum(d.confidence for d in picked) / len(picked))
    span = picked[0].box.x, picked[-1].box.x2
    return CountdownReading(int(text), conf,
                            Box(roi.x + span[0], roi.y, max(1, span[1] - span[0]), roi.h),
                            source="digits")


class ProgressDrain:
    """Track per-station progress to know when cooking is about to finish.

    A station that is `busy` and whose measured progress is no longer rising is
    either stuck (bad detection) or finishing. We treat a *rise then flatten*
    pattern with a known bar geometry as `almost_ready` and expose the recent
    slope so callers can require the bar to be near full before tapping.
    """

    def __init__(self, window: int = 4):
        self.window = window
        self._hist: dict[str, list[float]] = {}

    def update(self, station_id: str, progress: float | None, state: str) -> dict:
        hist = self._hist.setdefault(station_id, [])
        if progress is not None:
            hist.append(float(progress))
            del hist[:-self.window]
        slope = 0.0
        if len(hist) >= 2:
            slope = (hist[-1] - hist[0]) / max(1, len(hist) - 1)
        full = hist[-1] if hist else None
        almost_ready = bool(
            state == "busy" and full is not None and full >= 0.8 and abs(slope) <= 0.06
        )
        return {
            "station": station_id,
            "progress": None if full is None else round(full, 3),
            "slope": round(slope, 3),
            "samples": len(hist),
            "almost_ready": almost_ready,
        }

    def reset(self, station_id: str | None = None) -> None:
        if station_id is None:
            self._hist.clear()
        else:
            self._hist.pop(station_id, None)
