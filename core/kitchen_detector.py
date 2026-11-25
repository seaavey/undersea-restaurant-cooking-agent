"""Calibrated 6-station and ready-item detector for Undersea Restaurant.

All pixel boxes, green dial HSV bounds, ready-item slot coordinates, and the
``in_kitchen`` landmark gate were measured from untouched 1612x720 frames
(``frame_kitchen_empty.png``, ``assets/fixtures/real/003..006.png``) and the
manual 30 fps recording (``logs/videos/demo-manual-20261122.mp4``, scaled
uniformly from 1600x720 -> 1612x720).

``core/fryer_state.py`` retains its original ``idle``/``occupied`` contract;
this module provides dial-aware station and ready-item state alongside it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import cv2
import numpy as np

from .types import Box, Point

if TYPE_CHECKING:
    from .order_detector import StationSlot

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE_PATH = Path("assets/reference/real_session/frame_kitchen_empty.png")

BASE_W = 1612
BASE_H = 720

# Static regions unobstructed during active un-dimmed gameplay.
_IN_KITCHEN_LANDMARKS: tuple[tuple[int, int, int, int], ...] = (
    (120, 420, 120, 90),   # ice-cream machine top-left swirl
    (605, 520, 55, 165),   # oven left panel knobs
    (1185, 505, 220, 38),  # grill control knobs row
)

# Measured 1612x720 station geometry
_SODA_SLOTS: tuple[tuple[int, int, int, int], ...] = (
    (236, 336, 44, 62),
    (280, 344, 44, 62),
    (322, 330, 44, 62),
)
_SODA_DIALS: tuple[tuple[int, int, int, int], ...] = (
    (248, 288, 36, 36),
    (290, 300, 36, 36),
    (327, 280, 36, 36),
)

_ICECREAM_SLOTS: tuple[tuple[int, int, int, int], ...] = (
    (184, 602, 44, 68),
    (235, 600, 44, 68),
    (286, 578, 44, 68),
)
_ICECREAM_DIALS: tuple[tuple[int, int, int, int], ...] = (
    (190, 648, 36, 36),
    (240, 645, 36, 36),
    (290, 622, 36, 36),
)

_FRYER_L_OIL = (376, 516, 70, 60)
_FRYER_L_DIAL = (394, 583, 36, 36)
_CHICKEN_PLATES: tuple[tuple[int, int, int, int], ...] = (
    (400, 362, 74, 46),
    (396, 428, 76, 48),
)

_FRYER_R_OIL = (474, 516, 70, 60)
_FRYER_R_DIAL = (478, 584, 36, 36)
_FRIES_CARTONS: tuple[tuple[int, int, int, int], ...] = (
    (505, 355, 72, 46),
    (502, 428, 74, 44),
)

_OVEN_DOUGHS: tuple[tuple[tuple[int, int, int, int], tuple[int, int]], ...] = (
    ((758, 354, 90, 54), (805, 385)),
    ((758, 434, 90, 54), (805, 462)),
)
_OVEN_SHELVES: tuple[tuple[int, int, int, int], ...] = (
    (685, 535, 138, 48),
    (685, 590, 138, 45),
    (685, 642, 138, 48),
)
_OVEN_DIALS: tuple[tuple[int, int, int, int], ...] = (
    (848, 550, 36, 36),
    (848, 612, 36, 36),
    (848, 674, 36, 36),
)

_GRILL_GRATES: tuple[tuple[int, int, int, int], ...] = (
    (1194, 386, 72, 50),
    (1308, 386, 72, 50),
    (1206, 444, 72, 50),
    (1320, 444, 72, 50),
)
_GRILL_DIALS: tuple[tuple[int, int, int, int], ...] = (
    (1235, 372, 36, 36),
    (1348, 372, 36, 36),
    (1253, 434, 36, 36),
    (1362, 434, 36, 36),
)
_BURGER_PLATES: tuple[tuple[int, int, int, int], ...] = (
    (886, 344, 82, 66),
    (986, 344, 82, 66),
    (890, 408, 82, 70),
    (990, 408, 82, 70),
)


@dataclass
class KitchenSnapshot:
    """Calibrated kitchen perception snapshot scaled to caller coordinates."""

    in_kitchen: bool
    stations: list[StationSlot]
    ready_items: list[str]
    ready_sources: dict[str, list[Point]] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    recreate_sequences: dict[str, list[Point]] = field(default_factory=dict)


class KitchenDetector:
    """Read kitchen stations, green progress dials, and ready dish pickup points."""

    def __init__(self, baseline_path: str | Path = DEFAULT_BASELINE_PATH):
        p = Path(baseline_path)
        if not p.is_absolute() and not p.exists():
            candidate = _REPO_ROOT / p
            if candidate.exists():
                p = candidate
        self.baseline_path = p
        self._baseline_1612: np.ndarray | None = None
        if p.exists():
            im = cv2.imread(str(p))
            if im is not None and im.size > 0:
                if im.shape[1] != BASE_W or im.shape[0] != BASE_H:
                    im = cv2.resize(im, (BASE_W, BASE_H))
                self._baseline_1612 = im

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _scale_pt(x: int, y: int, sx: float, sy: float) -> Point:
        return Point(int(round(x * sx)), int(round(y * sy)))

    @classmethod
    def _scale_seq(cls, pts: list[tuple[int, int]], sx: float, sy: float) -> list[Point]:
        return [cls._scale_pt(x, y, sx, sy) for x, y in pts]

    @staticmethod
    def _scale_box(box: tuple[int, int, int, int], sx: float, sy: float) -> Box:
        x, y, w, h = box
        return Box(
            int(round(x * sx)),
            int(round(y * sy)),
            max(1, int(round(w * sx))),
            max(1, int(round(h * sy))),
        )

    @staticmethod
    def _center(box: tuple[int, int, int, int]) -> tuple[int, int]:
        x, y, w, h = box
        return x + w // 2, y + h // 2

    @staticmethod
    def _mean_abs_diff(work: np.ndarray, base: np.ndarray,
                       box: tuple[int, int, int, int]) -> float:
        x, y, w, h = box
        a = work[y : y + h, x : x + w].astype(np.int16)
        b = base[y : y + h, x : x + w].astype(np.int16)
        return float(np.abs(a - b).mean())

    @staticmethod
    def _dial_px(work: np.ndarray, box: tuple[int, int, int, int]) -> int:
        x, y, w, h = box
        hsv = cv2.cvtColor(work[y : y + h, x : x + w], cv2.COLOR_BGR2HSV)
        mask = (
            (hsv[:, :, 0] >= 45)
            & (hsv[:, :, 0] <= 78)
            & (hsv[:, :, 1] >= 140)
            & (hsv[:, :, 2] >= 120)
        )
        return int(mask.sum())

    # ------------------------------------------------------------------ main
    def detect(self, img: np.ndarray) -> KitchenSnapshot:
        """Inspect a landscape BGR screenshot and return kitchen state."""
        from .order_detector import StationSlot

        if img is None or not isinstance(img, np.ndarray) or img.ndim < 3:
            return KitchenSnapshot(False, [], [], {}, {"reason": "invalid_image"})
        h, w = img.shape[:2]
        if w <= 0 or h <= 0 or h > w:
            return KitchenSnapshot(False, [], [], {}, {"reason": "non_landscape"})
        base = self._baseline_1612
        if base is None:
            return KitchenSnapshot(False, [], [], {}, {"reason": "missing_baseline"})

        work = img if (w == BASE_W and h == BASE_H) else cv2.resize(img, (BASE_W, BASE_H))
        sx = w / float(BASE_W)
        sy = h / float(BASE_H)

        # ---- in_kitchen gate
        diffs = [self._mean_abs_diff(work, base, lm) for lm in _IN_KITCHEN_LANDMARKS]
        median_diff = sorted(diffs)[1]
        fx, fy, fw, fh = _FRYER_L_OIL
        oil_r = float(work[fy : fy + fh, fx : fx + fw, 2].mean())
        if not (median_diff < 16.0 and oil_r >= 215.0):
            return KitchenSnapshot(
                False, [], [], {},
                {"median_diff": round(median_diff, 2), "oil_r": round(oil_r, 2)},
            )

        stations: list[StationSlot] = []
        ready_sources: dict[str, list[Point]] = {}
        details: dict[str, Any] = {
            "median_diff": round(median_diff, 2),
            "oil_r": round(oil_r, 2),
        }

        # ---- 1. Soda dispenser (3 cups)
        soda_states: list[str] = []
        soda_dials: list[int] = []
        soda_pts: list[Point] = []
        for s_box, d_box in zip(_SODA_SLOTS, _SODA_DIALS):
            dial = self._dial_px(work, d_box)
            diff = self._mean_abs_diff(work, base, s_box)
            soda_dials.append(dial)
            if dial >= 35:
                soda_states.append("cooking")
            elif diff >= 25.0:
                soda_states.append("ready")
                cx, cy = self._center(s_box)
                soda_pts.append(self._scale_pt(cx, cy, sx, sy))
            else:
                soda_states.append("empty")
        if soda_pts:
            ready_sources["soda"] = soda_pts
        soda_st = (
            "busy" if "cooking" in soda_states
            else ("idle" if "empty" in soda_states else "occupied")
        )
        soda_empty = soda_states.count("empty")
        soda_seq = [(280, 310)] * soda_empty if soda_st == "idle" else []
        stations.append(StationSlot(
            id="soda",
            open_point=self._scale_pt(280, 310, sx, sy),
            box=self._scale_box((225, 225, 150, 185), sx, sy),
            state=soda_st,
            progress=1.0 if soda_st == "occupied" else (0.5 if soda_st == "busy" else 0.0),
            progress_confidence=0.9,
            product=None,
            confidence=0.95,
            job_eta=0.25,
            tap_sequence=self._scale_seq(soda_seq, sx, sy),
        ))
        details["soda"] = {"slots": soda_states, "dials": soda_dials}

        # ---- 2. Ice-cream dispenser (3 cones)
        ice_states: list[str] = []
        ice_dials: list[int] = []
        ice_pts: list[Point] = []
        for s_box, d_box in zip(_ICECREAM_SLOTS, _ICECREAM_DIALS):
            dial = self._dial_px(work, d_box)
            diff = self._mean_abs_diff(work, base, s_box)
            ice_dials.append(dial)
            if dial >= 35:
                ice_states.append("cooking")
            elif diff >= 25.0:
                ice_states.append("ready")
                cx, cy = self._center(s_box)
                ice_pts.append(self._scale_pt(cx, cy, sx, sy))
            else:
                ice_states.append("empty")
        if ice_pts:
            ready_sources["icecream"] = ice_pts
        ice_st = (
            "busy" if "cooking" in ice_states
            else ("idle" if "empty" in ice_states else "occupied")
        )
        ice_empty = ice_states.count("empty")
        ice_seq = [(225, 450)] * ice_empty if ice_st == "idle" else []
        stations.append(StationSlot(
            id="icecream",
            open_point=self._scale_pt(225, 450, sx, sy),
            box=self._scale_box((160, 400, 185, 290), sx, sy),
            state=ice_st,
            progress=1.0 if ice_st == "occupied" else (0.5 if ice_st == "busy" else 0.0),
            progress_confidence=0.9,
            product=None,
            confidence=0.95,
            job_eta=0.25,
            tap_sequence=self._scale_seq(ice_seq, sx, sy),
        ))
        details["icecream"] = {"slots": ice_states, "dials": ice_dials}

        # ---- 3. Fryer chicken (left basket + 2 plates)
        lx, ly, lw, lh = _FRYER_L_OIL
        fl_green = float(work[ly : ly + lh, lx : lx + lw, 1].mean())
        fl_occ = fl_green < 182.5
        fl_dial = self._dial_px(work, _FRYER_L_DIAL)
        ch_ready = [self._mean_abs_diff(work, base, p) >= 25.0 for p in _CHICKEN_PLATES]
        ch_pts = [
            self._scale_pt(*self._center(p), sx, sy)
            for p, rdy in zip(_CHICKEN_PLATES, ch_ready) if rdy
        ]
        if ch_pts:
            ready_sources["chicken"] = ch_pts
        if fl_dial >= 35:
            fc_state, fc_prod, fc_tap, fc_box, fc_eta = (
                "busy", None, (408, 550), (362, 505, 100, 180), 0.25
            )
            fc_seq: list[tuple[int, int]] = []
        elif fl_occ and not all(ch_ready):
            fc_state, fc_prod, fc_tap, fc_box, fc_eta = (
                "ready", "chicken", (408, 550), (362, 345, 125, 250), 0.0
            )
            fc_seq = [(408, 550), (412, 652)]
        elif not fl_occ:
            fc_state, fc_prod, fc_tap, fc_box, fc_eta = (
                "idle", None, (412, 652), (362, 505, 100, 180), 0.25
            )
            fc_seq = [(412, 652)]
        else:
            fc_state, fc_prod, fc_tap, fc_box, fc_eta = (
                "occupied", None, (408, 550), (362, 505, 100, 180), 0.25
            )
            fc_seq = []
        stations.append(StationSlot(
            id="fryer_chicken",
            open_point=self._scale_pt(fc_tap[0], fc_tap[1], sx, sy),
            box=self._scale_box(fc_box, sx, sy),
            state=fc_state,
            progress=1.0 if fc_state == "ready" else (0.5 if fc_state == "busy" else 0.0),
            progress_confidence=0.9,
            product=fc_prod,
            confidence=0.95,
            job_eta=fc_eta,
            tap_sequence=self._scale_seq(fc_seq, sx, sy),
        ))
        details["fryer_chicken"] = {
            "oil_g": round(fl_green, 1), "occupied": fl_occ,
            "dial": fl_dial, "plates": ch_ready,
        }

        # ---- 4. Fryer fries (right basket + 2 cartons)
        rx, ry, rw, rh = _FRYER_R_OIL
        fr_green = float(work[ry : ry + rh, rx : rx + rw, 1].mean())
        fr_occ = fr_green < 190.0
        fr_dial = self._dial_px(work, _FRYER_R_DIAL)
        fi_ready = [self._mean_abs_diff(work, base, p) >= 25.0 for p in _FRIES_CARTONS]
        fi_pts = [
            self._scale_pt(*self._center(p), sx, sy)
            for p, rdy in zip(_FRIES_CARTONS, fi_ready) if rdy
        ]
        if fi_pts:
            ready_sources["fries"] = fi_pts
        if fr_dial >= 35:
            ff_state, ff_prod, ff_tap, ff_box, ff_eta = (
                "busy", None, (495, 550), (460, 505, 100, 180), 0.25
            )
            ff_seq: list[tuple[int, int]] = []
        elif fr_occ and not all(fi_ready):
            ff_state, ff_prod, ff_tap, ff_box, ff_eta = (
                "ready", "fries", (495, 550), (460, 345, 125, 250), 0.0
            )
            ff_seq = [(495, 550), (492, 658)]
        elif not fr_occ:
            ff_state, ff_prod, ff_tap, ff_box, ff_eta = (
                "idle", None, (492, 658), (460, 505, 100, 180), 0.25
            )
            ff_seq = [(492, 658)]
        else:
            ff_state, ff_prod, ff_tap, ff_box, ff_eta = (
                "occupied", None, (495, 550), (460, 505, 100, 180), 0.25
            )
            ff_seq = []
        stations.append(StationSlot(
            id="fryer_fries",
            open_point=self._scale_pt(ff_tap[0], ff_tap[1], sx, sy),
            box=self._scale_box(ff_box, sx, sy),
            state=ff_state,
            progress=1.0 if ff_state == "ready" else (0.5 if ff_state == "busy" else 0.0),
            progress_confidence=0.9,
            product=ff_prod,
            confidence=0.95,
            job_eta=ff_eta,
            tap_sequence=self._scale_seq(ff_seq, sx, sy),
        ))
        details["fryer_fries"] = {
            "oil_g": round(fr_green, 1), "occupied": fr_occ,
            "dial": fr_dial, "cartons": fi_ready,
        }

        # ---- 5. Oven (2 dough prep slots + 3 baking shelves -> pizza)
        dough_info: list[dict[str, Any]] = []
        ready_dough_taps: list[tuple[int, int]] = []
        for d_box, d_tap in _OVEN_DOUGHS:
            dx, dy, dw, dh = d_box
            hsv = cv2.cvtColor(work[dy : dy + dh, dx : dx + dw], cv2.COLOR_BGR2HSV)
            saus_px = int((((hsv[:, :, 0] <= 12) | (hsv[:, :, 0] >= 165))
                           & (hsv[:, :, 1] >= 90) & (hsv[:, :, 2] >= 100)).sum())
            whi_px = int(((hsv[:, :, 1] < 55) & (hsv[:, :, 2] > 195)).sum())
            has_sausage = saus_px >= 850
            has_onion = whi_px >= 40
            dough_ready = has_sausage and has_onion
            if dough_ready:
                ready_dough_taps.append(d_tap)
            dough_info.append({
                "saus_px": saus_px,
                "whi_px": whi_px,
                "has_sausage": has_sausage,
                "has_onion": has_onion,
                "ready": dough_ready,
            })

        shelf_states: list[str] = []
        shelf_dials: list[int] = []
        pizza_pts: list[Point] = []
        for sh_box, sh_dial_box in zip(_OVEN_SHELVES, _OVEN_DIALS):
            dial = self._dial_px(work, sh_dial_box)
            diff = self._mean_abs_diff(work, base, sh_box)
            sx0, sy0, sw0, sh0 = sh_box
            sh_hsv = cv2.cvtColor(work[sy0 : sy0 + sh0, sx0 : sx0 + sw0], cv2.COLOR_BGR2HSV)
            sh_saus = int(
                (((sh_hsv[:, :, 0] <= 12) | (sh_hsv[:, :, 0] >= 165))
                 & (sh_hsv[:, :, 1] >= 85) & (sh_hsv[:, :, 2] >= 90)).sum()
            )
            shelf_dials.append(dial)
            if dial >= 35:
                shelf_states.append("baking")
            elif diff >= 28.0 and sh_saus >= 120:
                shelf_states.append("ready")
                cx, cy = self._center(sh_box)
                pizza_pts.append(self._scale_pt(cx, cy, sx, sy))
            else:
                shelf_states.append("empty")
        if pizza_pts:
            ready_sources["pizza"] = pizza_pts

        # Treat each shelf independently: a baking pizza occupies its own
        # shelf, but must not hide the other measured-empty shelves from the
        # planner. The tap sequence below only loads shelves counted as empty.
        if "empty" in shelf_states:
            empty_shelves = shelf_states.count("empty")
            n_first = min(len(_OVEN_DOUGHS), empty_shelves)
            extra = max(0, empty_shelves - n_first)
            if len(ready_dough_taps) >= n_first:
                wave1 = list(ready_dough_taps[:n_first])
                uses_toppings = extra > 0
            else:
                need_onion = sum(1 for d in dough_info if not d["has_onion"])
                need_saus = sum(1 for d in dough_info if not d["has_sausage"])
                top_seq: list[tuple[int, int]] = []
                for i in range(max(need_onion, need_saus)):
                    if i < need_onion:
                        top_seq.append((682, 388))
                    if i < need_saus:
                        top_seq.append((682, 464))
                load_taps = [d_tap for _, d_tap in _OVEN_DOUGHS[:n_first]]
                wave1 = top_seq + load_taps
                uses_toppings = True
            extra_seq = [(682, 388), (682, 464), _OVEN_DOUGHS[0][1]] * extra
            ov_seq = wave1 + extra_seq
            ov_tap = ov_seq[0]
            ov_box = (635, 345, 255, 360) if uses_toppings else (670, 345, 220, 360)
            ov_eta = 0.25
            ov_state = "idle"
        elif "baking" in shelf_states:
            ov_state, ov_tap, ov_box, ov_eta = (
                "busy", (805, 385), (670, 520, 220, 185), 0.25
            )
            ov_seq = []
        else:
            ov_state, ov_tap, ov_box, ov_eta = (
                "occupied", (805, 385), (670, 520, 220, 185), 0.25
            )
            ov_seq = []
        stations.append(StationSlot(
            id="oven",
            open_point=self._scale_pt(ov_tap[0], ov_tap[1], sx, sy),
            box=self._scale_box(ov_box, sx, sy),
            state=ov_state,
            progress=1.0 if ov_state == "occupied" else (0.5 if ov_state == "busy" else 0.0),
            progress_confidence=0.9,
            product=None,
            confidence=0.95,
            job_eta=ov_eta,
            tap_sequence=self._scale_seq(ov_seq, sx, sy),
        ))
        details["oven"] = {
            "shelves": shelf_states, "dials": shelf_dials, "doughs": dough_info,
        }

        # ---- 6a/6b. Grill (4 grates) + Plateprep (4 burger plates)
        grill_states: list[str] = []
        grill_dials: list[int] = []
        cooked_centers: list[tuple[int, int]] = []
        for g_box, g_dial_box in zip(_GRILL_GRATES, _GRILL_DIALS):
            dial = self._dial_px(work, g_dial_box)
            diff = self._mean_abs_diff(work, base, g_box)
            grill_dials.append(dial)
            if dial >= 35:
                grill_states.append("cooking")
            elif diff >= 25.0:
                grill_states.append("cooked")
                cooked_centers.append(self._center(g_box))
            else:
                grill_states.append("empty")

        plate_info: list[dict[str, Any]] = []
        burger_pts: list[Point] = []
        for p_box in _BURGER_PLATES:
            px, py, pw, ph = p_box
            # Warm golden-brown pixels in inset lower half ignore neutral grey toast banners.
            bun_crop = work[py + ph // 2 : py + ph - 4, px + 8 : px + pw - 8]
            bun_hsv = cv2.cvtColor(bun_crop, cv2.COLOR_BGR2HSV)
            warm_px = int(
                ((bun_hsv[:, :, 0] <= 30) & (bun_hsv[:, :, 1] >= 95) & (bun_hsv[:, :, 2] >= 90)).sum()
            )
            has_bun = warm_px >= 800

            crop = work[py : py + ph, px : px + pw]
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            green_px = int(
                ((hsv[:, :, 0] >= 35) & (hsv[:, :, 0] <= 80)
                 & (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 80)).sum()
            )
            red8_px = int(
                (((hsv[:, :, 0] <= 8) | (hsv[:, :, 0] >= 172))
                 & (hsv[:, :, 1] >= 150) & (hsv[:, :, 2] >= 120)).sum()
            )
            lhsv = hsv[int(ph * 0.35) :, :]
            brown_px = int(
                ((lhsv[:, :, 0] >= 6) & (lhsv[:, :, 0] <= 20)
                 & (lhsv[:, :, 1] >= 95) & (lhsv[:, :, 2] >= 35) & (lhsv[:, :, 2] <= 130)).sum()
            )
            has_lettuce = has_bun and (green_px >= 200)
            has_tomato = has_bun and (red8_px >= 150)
            has_patty = has_bun and (brown_px >= 120)
            complete = has_bun and has_lettuce and has_tomato and has_patty
            if complete:
                cx, cy = self._center(p_box)
                burger_pts.append(self._scale_pt(cx, cy, sx, sy))
            plate_info.append({
                "warm_px": warm_px,
                "green_px": green_px,
                "red8_px": red8_px,
                "brown_px": brown_px,
                "has_bun": has_bun,
                "has_lettuce": has_lettuce,
                "has_tomato": has_tomato,
                "has_patty": has_patty,
                "complete": complete,
            })
        if burger_pts:
            ready_sources["burger"] = burger_pts

        cooked_count = grill_states.count("cooked")
        buns_needing_patty = sum(1 for p in plate_info if p["has_bun"] and not p["has_patty"])
        empty_grates = grill_states.count("empty")
        cooking_grates = grill_states.count("cooking")
        if cooked_centers and buns_needing_patty > 0:
            n_collect = min(len(cooked_centers), buns_needing_patty)
            n_reload = min(len(_GRILL_GRATES) - cooking_grates, empty_grates + n_collect)
            gr_seq = list(cooked_centers[:n_collect]) + [(1305, 565)] * n_reload
            gr_state, gr_prod, gr_tap, gr_box, gr_eta = (
                "ready", "patty", cooked_centers[0], (880, 340, 520, 165), 0.0
            )
        elif "cooking" in grill_states:
            gr_state, gr_prod, gr_tap, gr_box, gr_eta = (
                "busy", None, (1305, 565), (1185, 365, 225, 235), 0.25
            )
            gr_seq = []
        elif empty_grates > 0 and cooked_count < len(_GRILL_GRATES):
            gr_state, gr_prod, gr_tap, gr_box, gr_eta = (
                "idle", None, (1305, 565), (1185, 365, 225, 235), 0.25
            )
            gr_seq = [(1305, 565)] * empty_grates
        else:
            gr_state, gr_prod, gr_tap, gr_box, gr_eta = (
                "occupied", None, (1305, 565), (1185, 365, 225, 235), 0.25
            )
            gr_seq = []
        stations.append(StationSlot(
            id="grill",
            open_point=self._scale_pt(gr_tap[0], gr_tap[1], sx, sy),
            box=self._scale_box(gr_box, sx, sy),
            state=gr_state,
            progress=1.0 if gr_state == "ready" else (0.5 if gr_state == "busy" else 0.0),
            progress_confidence=0.9,
            product=gr_prod,
            confidence=0.95,
            job_eta=gr_eta,
            tap_sequence=self._scale_seq(gr_seq, sx, sy),
        ))

        missing_buns = sum(1 for p in plate_info if not p["has_bun"])
        missing_lettuce = sum(1 for p in plate_info if not p["has_lettuce"])
        missing_tomato = sum(1 for p in plate_info if not p["has_tomato"])
        veg_seq: list[tuple[int, int]] = []
        for i in range(max(missing_lettuce, missing_tomato)):
            if i < missing_lettuce:
                veg_seq.append((1140, 390))
            if i < missing_tomato:
                veg_seq.append((1140, 452))
        pp_seq = [(1115, 570)] * missing_buns + veg_seq
        if pp_seq:
            pp_state, pp_tap, pp_box = "idle", pp_seq[0], (880, 340, 290, 260)
        else:
            pp_state, pp_tap, pp_box = "occupied", (1115, 570), (880, 340, 270, 260)
        stations.append(StationSlot(
            id="plateprep",
            open_point=self._scale_pt(pp_tap[0], pp_tap[1], sx, sy),
            box=self._scale_box(pp_box, sx, sy),
            state=pp_state,
            progress=1.0 if pp_state == "occupied" else 0.0,
            progress_confidence=0.9,
            product=None,
            confidence=0.95,
            job_eta=0.0,
            tap_sequence=self._scale_seq(pp_seq, sx, sy),
        ))
        details["grill"] = {"grates": grill_states, "dials": grill_dials}
        details["plateprep"] = {"plates": plate_info}

        ready_items = sorted(ready_sources.keys())
        recreate_sequences: dict[str, list[Point]] = {
            "soda": self._scale_seq([(280, 310)], sx, sy),
            "icecream": self._scale_seq([(225, 450)], sx, sy),
        }
        if fl_occ and fl_dial < 35:
            recreate_sequences["chicken"] = self._scale_seq([(408, 550), (412, 652)], sx, sy)
        elif not fl_occ and fl_dial < 35:
            recreate_sequences["chicken"] = self._scale_seq([(412, 652)], sx, sy)

        if fr_occ and fr_dial < 35:
            recreate_sequences["fries"] = self._scale_seq([(495, 550), (492, 658)], sx, sy)
        elif not fr_occ and fr_dial < 35:
            recreate_sequences["fries"] = self._scale_seq([(492, 658)], sx, sy)

        if ready_dough_taps:
            recreate_sequences["pizza"] = self._scale_seq([ready_dough_taps[0]], sx, sy)
        elif dough_info[0]["has_onion"] and not dough_info[0]["has_sausage"]:
            recreate_sequences["pizza"] = self._scale_seq([(682, 464), _OVEN_DOUGHS[0][1]], sx, sy)
        elif dough_info[0]["has_sausage"] and not dough_info[0]["has_onion"]:
            recreate_sequences["pizza"] = self._scale_seq([(682, 388), _OVEN_DOUGHS[0][1]], sx, sy)
        else:
            recreate_sequences["pizza"] = self._scale_seq(
                [(682, 388), (682, 464), _OVEN_DOUGHS[0][1]], sx, sy
            )

        burger_rec: list[tuple[int, int]] = [(1115, 570), (1140, 390), (1140, 452)]
        if cooked_centers:
            burger_rec.extend([cooked_centers[0], (1305, 565)])
        elif empty_grates > 0:
            burger_rec.append((1305, 565))
        recreate_sequences["burger"] = self._scale_seq(burger_rec, sx, sy)

        return KitchenSnapshot(
            in_kitchen=True,
            stations=stations,
            ready_items=ready_items,
            ready_sources=ready_sources,
            details=details,
            recreate_sequences=recreate_sequences,
        )


__all__ = ["KitchenDetector", "KitchenSnapshot"]
