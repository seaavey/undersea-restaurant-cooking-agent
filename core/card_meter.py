"""Order deadline meter: the vertical bar on the left edge of an order card.

Observed on real device frames (assets/reference/real_session):
    * every order card has a vertical meter on its left edge;
    * the fill grows from the bottom upward;
    * it is a *countdown*: a fresher customer shows a longer fill, and the
      fill length stops changing once the in-game timer pauses.

Mapping the raw fill to remaining seconds needs ground truth, so this module
only reports `fill` (0..1) plus a confidence, and the scheduler treats it as
urgency ordering unless a calibration block (`order_meter.fill_at_first_seen`,
`order_meter.seconds_per_full_bar`) is configured.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from .types import Box


@dataclass
class MeterReading:
    fill: float
    confidence: float
    method: str
    box: Box | None = None

    @property
    def usable(self) -> bool:
        return self.confidence >= 0.5

    def as_dict(self) -> dict:
        return {"fill": round(float(self.fill), 3),
                "confidence": round(float(self.confidence), 3),
                "method": self.method}


def read_vertical_meter(img: np.ndarray, box: Box, min_saturation: int = 90,
                        min_value: int = 90,
                        fill_hue: tuple[int, int] | None = None,
                        fill_bgr: tuple[int, int, int] | None = None,
                        tolerance: int = 70) -> MeterReading:
    """Fraction of the bar filled from the bottom, plus confidence.

    Two modes:
      * colour mode (`fill_hue`, or the more reliable `fill_bgr` + `tolerance`):
        only pixels close to the fill colour count. The real order-card meter
        is a green (#1ED04F-ish) bar on a brown track, so `fill_bgr` is better
        than a hue window that also catches the yellow card art.
      * saturation mode: any saturated pixel counts as fill. Simpler, but the
        card's red-orange frame also matches, so it needs a tight box.

    `method` reports the anchoring that was found:
        vertical-bottom  fill grows from the bottom (real order-card countdown)
        vertical-top     fill hangs from the top
        vertical-mid     no anchor found; longest run used (lower confidence)

    Confidence < 0.5 means "do not trust this reading".
    """
    h_img, w_img = img.shape[:2]
    r = box.clip(w_img, h_img)
    if r.is_empty():
        return MeterReading(0.0, 0.0, "empty", box)
    crop = img[r.y:r.y2, r.x:r.x2]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    coloured = (hsv[:, :, 1] >= min_saturation) & (hsv[:, :, 2] >= min_value)
    if fill_bgr is not None:
        target = np.array(fill_bgr, dtype=np.int16)
        dist = np.abs(crop.astype(np.int16) - target).sum(axis=2)
        coloured = (dist <= tolerance) & (hsv[:, :, 1] >= min_saturation)
    if fill_hue is not None:
        lo, hi = fill_hue
        if lo <= hi:
            in_hue = (hsv[:, :, 0] >= lo) & (hsv[:, :, 0] <= hi)
        else:  # wrap-around band (e.g. red)
            in_hue = (hsv[:, :, 0] >= lo) | (hsv[:, :, 0] <= hi)
        coloured = coloured & in_hue
    if not coloured.any():
        return MeterReading(0.0, 0.2, "uniform", r)
    # a bar is a *vertical strip*: require the fill to appear in >= 30% of columns,
    # then take the per-row union across those columns (single-pixel noise dies).
    col_hits = coloured.sum(axis=0)
    # "strip" = columns whose fill-pixel count is at least half the busiest column
    strip_cols = col_hits >= max(1, int(0.5 * int(col_hits.max())))
    if not strip_cols.any():
        return MeterReading(0.0, 0.25, "no-strip", r)
    rows = _close_gaps(coloured[:, strip_cols].any(axis=1), max_gap=3)
    coverage = float(strip_cols.mean())
    # fill is measured from the bottom edge upward. Rows are collapsed into
    # segments so unrelated art above the bar (card text, dish icon) is skipped;
    # the segment touching the bottom edge wins.
    idx = np.flatnonzero(rows)
    if idx.size == 0:
        return MeterReading(0.0, 0.25, "no-fill", r)
    segments = np.split(idx, np.flatnonzero(np.diff(idx) > 1) + 1)
    bottom_gap = len(rows) - 1 - int(idx.max())
    if bottom_gap <= 3:
        # the fill reaches the bottom of the track: a bottom-anchored countdown
        bottom_seg = segments[-1]
        method = "vertical-bottom"
    elif int(idx.min()) <= 3:
        # the fill hangs from the top: a filling-up meter
        bottom_seg = segments[0]
        method = "vertical-top"
    else:
        # no anchor within a few px of either end (track padding, antialiasing):
        # take the longest run and say so, so callers can weight confidence
        bottom_seg = max(segments, key=len)
        method = "vertical-mid"
    filled = int(bottom_seg.size)
    ratio = filled / float(len(rows))
    # a bar-shaped crop: several coloured columns and a contiguous run
    contiguous = filled / max(1, int(rows.sum()))
    confidence = float(min(1.0, 0.4 * coverage + 0.6 * contiguous)) if filled else 0.25
    return MeterReading(ratio, confidence, method, r)


def _close_gaps(rows: np.ndarray, max_gap: int = 3) -> np.ndarray:
    """Bridge 1-px gaps caused by antialiasing so the bottom-anchored run is whole."""
    out = rows.copy()
    idx = np.flatnonzero(rows)
    if idx.size == 0:
        return out
    for a, b in zip(idx, idx[1:]):
        if 1 < b - a <= max_gap + 1:
            out[a:b] = True
    return out


def read_all_meters(img: np.ndarray, boxes: dict[str, Box]) -> dict[str, MeterReading]:
    return {name: read_vertical_meter(img, box) for name, box in boxes.items()}
