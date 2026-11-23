"""Read the Undersea Restaurant session timer and infer the Waktu upgrade level.

Evidence basis (all three sources must agree before a level is claimed):

1. The in-game clock badge is the ONLY per-round clock on screen. Its digits sit
   at a fixed position in the top-centre banner (measured on real 1612x720
   frames); the deadline meters on order cards are urgency, not time.
2. The upgrade card states the level effects in words: "Waktu permainan
   diperpanjang menjadi 60 / 90 / 120 detik setiap babak" (confirmed visually on
   the live Tingkatkan panel, 2026-11-23). That is the *effect per level*, not
   the current level -- the panel does not show which level the account owns.
3. assets/knowledge/shop_upgrades_2026.yaml holds those same three numbers with
   `current_account_verified: false`, so it is used only as a cross-check.

Consequence, and the reason this module never returns a level by default: the
active level can only be established by MEASURING a full round from its first
frame to the session-end overlay. A round that the caller cuts short (the
watchdog) proves nothing about the level. `infer_level` therefore requires
`round_completed=True`, taken from the session-end evidence, not the clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

# The clock badge digits, measured on a real 1612x720 gameplay frame
# (002_gameplay_confirmed_TAP_MULAI.png, 2026-11-23): a purple clock icon sits at
# x~630-720 in the dark top banner and the digits follow at x=805..825, y=22..36,
# each 9x14 px. The digits are PALE GREY (grey 60-77) on a slightly darker bar
# (grey ~26-40), so they are found by deviation from the local median -- a
# brightness threshold finds nothing here.
TIMER_BASE_SIZE = (1612, 720)
TIMER_DIGITS_BOX = (800, 14, 34, 28)
TIMER_DIGIT_MIN_AREA = 40
TIMER_DIGIT_MAX_W = 20
TIMER_DIGIT_MAX_H = 24
# Absolute brightness split, measured on the real badge: the bar sits at grey
# 26-40 and the digit strokes peak at 64-77. Threshold 65 yields exactly the two
# 9x14 glyphs (9 and 0); 55 and below merges them into one 22px blob, because
# the background column between the digits is only ~10 levels darker.
TIMER_DIGIT_MIN_BRIGHTNESS = 65
# Clock glyphs live in their own directory: assets/templates/digits/ holds the
# Mulai-button digit (a different scale) that TicketGuard matches against, and
# mixing the two families made a "0" score as "1".
TIMER_DIGITS_DIR = Path(__file__).resolve().parents[1] / "assets" / "templates" / "clock_digits"

# Reported per-level round length in seconds. Cross-checked against
# assets/knowledge/shop_upgrades_2026.yaml -> time_upgrade.reported_levels.
TIME_UPGRADE_SECONDS = {1: 60, 2: 90, 3: 120}
LEVEL_TOLERANCE_SECONDS = 3.0

UNVERIFIED = "unverified"
INSUFFICIENT_EVIDENCE = "insufficient_evidence"


@dataclass(frozen=True)
class TimerReading:
    """One clock reading, in game seconds remaining."""

    seconds: int | None
    confidence: float
    source: str = "unknown"

    @property
    def known(self) -> bool:
        return self.seconds is not None and self.confidence >= 0.5


@dataclass(frozen=True)
class LevelInference:
    """The result of trying to name the active Waktu level."""

    level: int | None
    status: str
    measured_seconds: float | None
    reason: str

    @property
    def verified(self) -> bool:
        return self.status == "verified"


def read_timer_from_image(img: np.ndarray | None) -> TimerReading:
    """Read the session clock digits from a 1612x720 gameplay frame.

    Fails closed: a portrait frame, a missing/blank badge or an unrecognised
    glyph returns ``seconds=None`` rather than guessing a number.
    """
    if img is None or img.ndim < 2:
        return TimerReading(None, 0.0, source="none")
    h_img, w_img = img.shape[:2]
    if w_img <= h_img:
        return TimerReading(None, 0.0, source="none")

    sx = w_img / float(TIMER_BASE_SIZE[0])
    sy = h_img / float(TIMER_BASE_SIZE[1])
    bx, by, bw, bh = TIMER_DIGITS_BOX
    x, y = int(round(bx * sx)), int(round(by * sy))
    w, h = max(1, int(round(bw * sx))), max(1, int(round(bh * sy)))
    if x + w > w_img or y + h > h_img:
        return TimerReading(None, 0.0, source="none")

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    zone = gray[y:y + h, x:x + w]
    mask = (zone > TIMER_DIGIT_MIN_BRIGHTNESS).astype(np.uint8) * 255
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    comps = []
    for i in range(1, n):
        cx, cy, cw, ch, area = (int(v) for v in stats[i])
        if area < TIMER_DIGIT_MIN_AREA:
            continue
        if cw > TIMER_DIGIT_MAX_W or ch > TIMER_DIGIT_MAX_H:
            continue
        if ch < cw:
            continue
        comps.append((cx, cy, cw, ch))
    if not comps:
        return TimerReading(None, 0.0, source="no_digits")
    comps.sort(key=lambda c: c[0])

    label, conf = _read_digits(zone, comps)
    if label is None or conf < 0.6:
        return TimerReading(None, conf, source="unreadable")
    try:
        return TimerReading(int(label), conf, source="session_clock")
    except ValueError:
        return TimerReading(None, conf, source="unreadable")


def _digit_templates() -> dict[str, np.ndarray]:
    """Load the shipped digit glyphs on a fixed grid for shape comparison."""
    out: dict[str, np.ndarray] = {}
    if not TIMER_DIGITS_DIR.exists():
        return out
    for png in sorted(TIMER_DIGITS_DIR.glob("*.png")):
        tpl = cv2.imread(str(png), cv2.IMREAD_GRAYSCALE)
        if tpl is None:
            continue
        name = png.stem.replace("digit_", "")
        ref = cv2.resize(tpl, (16, 24), interpolation=cv2.INTER_AREA)
        out[name] = (ref > 128).astype(np.uint8) * 255
    return out


def _read_digits(zone: np.ndarray, comps: list[tuple[int, int, int, int]]) -> tuple[str | None, float]:
    """Turn the located glyph boxes into a number.

    Only glyphs with a shipped template can be named; an unmatched glyph makes
    the whole reading unreadable rather than producing a made-up number.
    """
    templates = _digit_templates()
    if not templates:
        return None, 0.0
    digits: list[str] = []
    scores: list[float] = []
    for cx, cy, cw, ch in comps:
        patch = zone[cy:cy + ch, cx:cx + cw]
        glyph = (patch > TIMER_DIGIT_MIN_BRIGHTNESS).astype(np.uint8) * 255
        glyph = cv2.resize(glyph, (16, 24), interpolation=cv2.INTER_AREA)
        glyph = (glyph > 128).astype(np.uint8) * 255
        best_name, best_score = None, 0.0
        for name, tpl in templates.items():
            score = float(np.mean(glyph == tpl))
            if score > best_score:
                best_name, best_score = name, score
        if best_name is None or best_score < 0.55:
            return None, best_score
        digits.append(best_name)
        scores.append(best_score)
    return "".join(digits), min(scores)


def infer_level(measured_seconds: float | None, *, round_completed: bool,
                tolerance: float = LEVEL_TOLERANCE_SECONDS) -> LevelInference:
    """Name the Waktu level, only from a round that ran to its natural end.

    A watchdog-truncated round measures the watchdog, not the game, so it can
    never verify a level no matter what the clock says.
    """
    if measured_seconds is None:
        return LevelInference(None, INSUFFICIENT_EVIDENCE, None,
                              "no session duration measured")
    if not round_completed:
        return LevelInference(None, UNVERIFIED, measured_seconds,
                              "round ended by the watchdog, not by the game clock; "
                              "the duration measures the caller's limit, not the level")
    for level, seconds in TIME_UPGRADE_SECONDS.items():
        if abs(measured_seconds - seconds) <= tolerance:
            return LevelInference(level, "verified", measured_seconds,
                                  f"round ran {measured_seconds:.1f}s, within "
                                  f"{tolerance:.0f}s of LV{level}'s {seconds}s")
    return LevelInference(None, "no_matching_level", measured_seconds,
                          f"{measured_seconds:.1f}s matches no reported level "
                          f"({sorted(TIME_UPGRADE_SECONDS.values())}s)")
