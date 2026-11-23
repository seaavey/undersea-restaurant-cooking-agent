"""Read the round-end results panel's counters, or say they are unreadable.

What this module is for
-----------------------
Phase 5 of the v2 validation requires the *game's own* score to be reconciled
against the agent's counters. Without a reader, the only honest options are "copy
it by hand from the screenshot" or "report a discrepancy you cannot explain".

What is actually readable
-------------------------
The round-end card (``003_round_end_CONFIRM_ROUND_END.png``) lays three counters
out as label/value rows, values right-aligned near x=1005:

    Pesanan Diterima        30    y~247
    Item yang Disajikan     40    y~280
    Pesanan Tergesa Selesai  6    y~315

The *labels* are large cream text and are easy to locate. The *values* are small
brown glyphs (11x16 px, dark-on-cream) and are **not** reliably readable by the
shipped template families:

* digit heights are 16-17 px here vs 14 px in the HUD family, and rescaling an
  11x16 crop onto the templates' fixed 16x24 grid destroys the stroke shape;
* scoring the three real values against all ten ``hud_digits`` gave
  ``30 -> 39`` (margins +0.047/+0.010) and ``40 -> 49`` (+0.021/+0.005):
  the last digit is wrong in both cases and the separation is noise;
* the one single-digit row (``6``) happened to match, which is exactly the kind
  of coincidence that must not be generalised into a detector.

So this module reports a **row presence + raw value-box geometry** result, which
is enough to (a) find the panel, (b) know how many digits each value has, and
(c) hand a tight crop to a human or a vision model. It deliberately does not
return a number it cannot defend. ``read_value`` returns ``None`` and the caller
is expected to record ``score_unreadable`` rather than invent a score.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

# The round-end results card, measured on a real 1600x720 frame
# (003_round_end_CONFIRM_ROUND_END.png). Base geometry is in 1612x720 space.
PANEL_X0, PANEL_X1 = 540, 1075
ROW_Y = {
    "orders_received": 247,
    "items_served": 280,
    "urgent_completed": 315,
}
ROW_HALF_HEIGHT = 16
VALUE_X0, VALUE_X1 = 960, 1075

# A brown counter glyph on the cream card is DARK: the card's cream sits near
# grey 216 and the glyph strokes near 74-110, so the two classes are far apart.
CARD_MIN_BRIGHTNESS = 190
GLYPH_MAX_BRIGHTNESS = 150
GLYPH_MIN_AREA = 25
GLYPH_MIN_H = 10
GLYPH_MAX_H = 26
GLYPH_MIN_W = 3
GLYPH_MAX_W = 22


@dataclass(frozen=True)
class CounterRow:
    """One label/value row on the results panel.

    ``value`` is None unless the digits could be read with real separation.
    ``digit_count`` and ``value_box`` are always reported when the panel is found,
    because they are geometry and do not require naming a glyph.
    """

    name: str
    present: bool
    digit_count: int = 0
    value_box: tuple[int, int, int, int] | None = None
    value: int | None = None
    confidence: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class ScoreReading:
    """The whole panel's counters, plus why any of them is unavailable."""

    found: bool
    rows: dict[str, CounterRow] = field(default_factory=dict)
    source: str = "none"

    @property
    def items_served(self) -> int | None:
        row = self.rows.get("items_served")
        return row.value if row else None

    @property
    def orders_received(self) -> int | None:
        row = self.rows.get("orders_received")
        return row.value if row else None

    def as_dict(self) -> dict:
        return {
            "found": self.found,
            "source": self.source,
            "rows": {k: {"present": r.present, "value": r.value,
                         "digit_count": r.digit_count, "confidence": r.confidence,
                         "note": r.note}
                     for k, r in self.rows.items()},
        }


def _scaled_rows(h: int, w: int) -> tuple[float, int, int, int]:
    """Row y scale and the panel's value-column x range, scaled from base."""
    sx = w / 1612.0
    return sx, h, int(VALUE_X0 * sx), int(VALUE_X1 * sx)


def read_results_panel(img: np.ndarray | None) -> ScoreReading:
    """Locate the results panel's counters.

    Returns a reading whose ``found`` is False when the panel is not on screen.
    Rows are reported with their digit count and value box; ``value`` stays None
    because the glyphs are not separable (see the module docstring), so no caller
    can accidentally treat an unread row as measured.
    """
    if img is None or img.ndim < 2:
        return ScoreReading(False, source="no_frame")
    h, w = img.shape[:2]
    if w <= h:
        return ScoreReading(False, source="portrait")

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    sx, _sy, vx0, vx1 = _scaled_rows(h, w)

    rows: dict[str, CounterRow] = {}
    any_present = False
    for name, base_y in ROW_Y.items():
        y = int(base_y * (h / 720.0))
        y0, y1 = max(0, y - ROW_HALF_HEIGHT), min(h, y + ROW_HALF_HEIGHT)
        if y1 <= y0 or vx1 <= vx0:
            rows[name] = CounterRow(name, False, note="outside frame")
            continue
        band = gray[y0:y1, vx0:vx1]
        # The cream card must actually be there: its mean is ~216, a gameplay
        # frame at this position is nothing like it.
        card_px = float((band >= CARD_MIN_BRIGHTNESS).mean())
        if card_px < 0.35:
            rows[name] = CounterRow(name, False,
                                    note=f"no cream card (bright frac {card_px:.2f})")
            continue

        mask = (band < GLYPH_MAX_BRIGHTNESS).astype(np.uint8)
        n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, connectivity=8)
        glyphs = []
        for i in range(1, n):
            x, yy, gw, gh, area = (int(v) for v in stats[i])
            if area < GLYPH_MIN_AREA or gh < GLYPH_MIN_H or gh > GLYPH_MAX_H:
                continue
            if gw < GLYPH_MIN_W or gw > GLYPH_MAX_W or gh < gw:
                continue
            glyphs.append((x, yy, gw, gh))
        glyphs.sort(key=lambda g: g[0])

        if not glyphs:
            rows[name] = CounterRow(name, True, note="card present, no glyphs found")
            any_present = True
            continue

        gx0 = min(g[0] for g in glyphs) + vx0
        gy0 = min(g[1] for g in glyphs) + y0
        gx1 = max(g[0] + g[2] for g in glyphs) + vx0
        gy1 = max(g[1] + g[3] for g in glyphs) + y0
        any_present = True
        rows[name] = CounterRow(
            name, True, digit_count=len(glyphs),
            value_box=(gx0, gy0, gx1 - gx0, gy1 - gy0),
            value=None, confidence=0.0,
            note=("glyph shapes are not separable from the shipped template "
                  "families at this size; read the value from the crop"),
        )

    return ScoreReading(any_present, rows, source="results_card" if any_present else "none")


def crop_value(img: np.ndarray, row: CounterRow) -> np.ndarray | None:
    """A tight, upscaled crop of one counter, for a human or a vision model."""
    if img is None or row.value_box is None:
        return None
    x, y, w, h = row.value_box
    pad = 3
    ih, iw = img.shape[:2]
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1, y1 = min(iw, x + w + pad), min(ih, y + h + pad)
    if x1 <= x0 or y1 <= y0:
        return None
    return cv2.resize(img[y0:y1, x0:x1], None, fx=6, fy=6,
                      interpolation=cv2.INTER_NEAREST)


__all__ = ["CounterRow", "ScoreReading", "read_results_panel", "crop_value", "ROW_Y"]
