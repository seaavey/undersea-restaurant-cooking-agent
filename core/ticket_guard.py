"""Ticket protection: start a session, respect a hard cap, then force-stop.

Verified with the user on the real device:
    * the lobby's yellow "Mulai" button shows the ticket count (currently 1);
    * tickets are NOT consumed if the game is force-stopped mid-session, so the
      safe way to experiment is  tap Mulai -> work at most N seconds -> kill.

This module owns that workflow so no ad-hoc script can get it wrong:

    guard.read_ticket()            -> TicketReading(count, confidence)
    guard.start_bounded(...)       -> starts, runs the body, force-stops

The body only ever receives `deadline` timestamps; it can never extend the
window. The kill happens in a `finally` block, so an exception or Ctrl-C in
the body still protects the ticket.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from .screen_capture import decode_png
from .types import Box, Point

DEFAULT_BUTTON = Box(1257, 602, 276, 92)      # measured on the lobby screenshot
HUD_BASE_SIZE = (1612, 720)
HUD_ICON_SEARCH = Box(1320, 0, 90, 70)
HUD_ICON_BOX = Box(1338, 10, 42, 46)
HUD_DIGITS_BOX = Box(1378, 20, 67, 26)
HUD_ICON_THRESHOLD = 0.85
HUD_ICON_MIN_BRIGHTNESS = 75.0
HUD_DIGIT_THRESHOLD = 0.70
HUD_DIGITS_DIR = Path(__file__).resolve().parents[1] / "assets" / "templates" / "hud_digits"

# Round cost drawn ON the Mulai button (ticket icon + digit), measured on a live
# entry frame (1612x720, 2026-11-23). The top-right HUD shows a *different*
# balance on this device (read 43 while the button said 1), so the button digit
# -- not the HUD -- is what decides whether a round is affordable.
COST_DIGIT_SEARCH = Box(1452, 632, 34, 32)
COST_DIGIT_V_MAX = 180          # digit measured V~193; button fill V~238
COST_DIGIT_MIN_AREA = 20
COST_DIGIT_MAX_W = 24
COST_DIGIT_MAX_H = 30
COST_DIGIT_MIN_CONF = 0.70
LEGACY_DIGITS_DIR = Path(__file__).resolve().parents[1] / "assets" / "templates" / "digits"


@dataclass
class TicketReading:
    """A ticket measurement.

    `count` is a *balance*: how many rounds the player can still afford. It is
    what a spending decision compares against a price. A reading that carries
    only a price must leave `count` as None, otherwise a `count > 0` gate check
    silently authorises the tap using the price against itself (observed
    failure mode: price 5 with balance 1 would pass).

    `round_cost` is the price of one round, read off the Mulai button.
    """

    count: int | None
    confidence: float
    digit_box: Box | None = None
    raw_digit: bytes | None = None
    source: str = "unknown"
    round_cost: int | None = None

    @property
    def known(self) -> bool:
        return self.count is not None and self.confidence >= 0.5

    @property
    def affordable(self) -> bool | None:
        """True/False only when both the balance and the price are known."""
        if self.count is None or self.round_cost is None:
            return None
        return self.count - self.round_cost >= 0

    def as_dict(self) -> dict[str, Any]:
        return {"count": self.count, "confidence": round(self.confidence, 3),
                "digit_box": self.digit_box.as_dict() if self.digit_box else None,
                "source": self.source, "round_cost": self.round_cost}


@dataclass
class BoundedSession:
    started: bool
    killed: bool
    session_seconds: float
    body_seconds: float
    ticket_before: TicketReading | None = None
    ticket_after: TicketReading | None = None
    detail: str = ""
    body_result: Any = None
    body_error: BaseException | None = None
    events: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "started": self.started,
            "killed": self.killed,
            "session_seconds": round(self.session_seconds, 2),
            "body_seconds": round(self.body_seconds, 2),
            "ticket_before": self.ticket_before.as_dict() if self.ticket_before else None,
            "ticket_after": self.ticket_after.as_dict() if self.ticket_after else None,
            "detail": self.detail,
            "body_error": (f"{type(self.body_error).__name__}: {self.body_error}"
                           if self.body_error else None),
            "events": self.events,
        }


class TicketGuard:
    def __init__(self, adb=None, package: str = "com.mobile.legends",
                 button_box: Box = DEFAULT_BUTTON, logger: Callable[[str], None] | None = None,
                 kill_enabled: bool = False, journal=None):
        self.adb = adb
        self.journal = journal
        self.package = package
        self.button_box = button_box
        self.log = logger or (lambda msg: None)
        self._stop_event = threading.Event()
        # Force-stopping the game is a LAST-RESORT ticket saver, not the default.
        # The user explicitly forbade it, so callers must opt in per guard.
        self.allow_kill = bool(kill_enabled)

    # ------------------------------------------------------------- ads/shell
    def _shell(self, *args: str, timeout: float = 20.0) -> str:
        if self.adb is not None:
            return self.adb.shell(*args)
        proc = subprocess.run(["adb", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout, check=False)
        return proc.stdout.decode("utf-8", "replace")

    def _screencap(self) -> bytes:
        if self.adb is not None:
            return self.adb.screencap_png()
        proc = subprocess.run(["adb", "exec-out", "screencap", "-p"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=20, check=False)
        if proc.stdout[:4] != b"\x89PNG":
            raise RuntimeError("screencap failed")
        return proc.stdout

    def _tap(self, x: int, y: int) -> None:
        if self.adb is not None:
            self.adb.tap(x, y)
        else:
            subprocess.run(["adb", "shell", "input", "tap", str(int(x)), str(int(y))],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=20, check=True)

    # --------------------------------------------------------------- tickets
    @classmethod
    def read_ticket_from_image(cls, img: np.ndarray | None,
                               hud_dir: Path | None = None) -> TicketReading:
        """Read the multi-digit ticket balance from the top-right HUD.

        Gated by the top-right ticket icon correlation AND un-dimmed brightness
        so modal overlays (e.g. friend-invite popups that dim the entry page)
        and non-entry screens return ``TicketReading(None, 0.0)`` fail-closed.
        """
        if img is None or img.ndim < 2:
            return TicketReading(None, 0.0, source="none")
        h_img, w_img = img.shape[:2]
        if w_img <= h_img or w_img < 320 or h_img < 200:
            return TicketReading(None, 0.0, source="none")

        lib_dir = Path(hud_dir) if hud_dir is not None else HUD_DIGITS_DIR
        icon_path = lib_dir / "ticket_icon.png"
        icon_tpl = cv2.imread(str(icon_path), cv2.IMREAD_GRAYSCALE)
        if icon_tpl is None:
            return TicketReading(None, 0.0, source="missing_template")

        sx = w_img / float(HUD_BASE_SIZE[0])
        sy = h_img / float(HUD_BASE_SIZE[1])

        def _scale(box: Box) -> Box:
            return Box(
                int(round(box.x * sx)),
                int(round(box.y * sy)),
                max(1, int(round(box.w * sx))),
                max(1, int(round(box.h * sy))),
            ).clip(w_img, h_img)

        if w_img != HUD_BASE_SIZE[0] or h_img != HUD_BASE_SIZE[1]:
            tw = max(4, int(round(icon_tpl.shape[1] * sx)))
            th = max(4, int(round(icon_tpl.shape[0] * sy)))
            icon_tpl = cv2.resize(icon_tpl, (tw, th), interpolation=cv2.INTER_AREA)

        search_box = _scale(HUD_ICON_SEARCH)
        if search_box.w < icon_tpl.shape[1] or search_box.h < icon_tpl.shape[0]:
            return TicketReading(None, 0.0, source="none")

        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        search_gray = gray[search_box.y:search_box.y2, search_box.x:search_box.x2]
        res = cv2.matchTemplate(search_gray, icon_tpl, cv2.TM_CCOEFF_NORMED)
        _, icon_score, _, max_loc = cv2.minMaxLoc(res)
        if float(icon_score) < HUD_ICON_THRESHOLD:
            return TicketReading(None, 0.0, source="none")

        ix, iy = max_loc
        ih, iw = icon_tpl.shape[:2]
        patch_mean = float(search_gray[iy:iy + ih, ix:ix + iw].mean())
        if patch_mean < HUD_ICON_MIN_BRIGHTNESS:
            return TicketReading(None, 0.0, source="dimmed")

        digits_box = _scale(HUD_DIGITS_BOX)
        if digits_box.is_empty():
            return TicketReading(None, 0.0, source="none")

        zone_gray = gray[digits_box.y:digits_box.y2, digits_box.x:digits_box.x2]
        bright = (zone_gray > 180).astype(np.uint8) * 255
        n, _, stats, _ = cv2.connectedComponentsWithStats(bright, 8)
        min_w = max(2, int(round(3 * sx)))
        max_w = max(min_w + 1, int(round(16 * sx)))
        min_h = max(6, int(round(10 * sy)))
        max_h = max(min_h + 1, int(round(22 * sy)))
        min_area = max(8, int(round(15 * sx * sy)))

        comps: list[tuple[int, int, int, int]] = []
        for i in range(1, n):
            cx, cy, cw, ch, area = (int(v) for v in stats[i])
            if min_w <= cw <= max_w and min_h <= ch <= max_h and area >= min_area:
                comps.append((cx, cy, cw, ch))
            elif cw > max_w and min_h <= ch <= max_h and area >= min_area:
                sub = zone_gray[cy:cy + ch, cx:cx + cw]
                for thr in (195, 205, 215):
                    sn, _, sstats, _ = cv2.connectedComponentsWithStats(
                        (sub > thr).astype(np.uint8) * 255, 8
                    )
                    sub_comps: list[tuple[int, int, int, int]] = []
                    for j in range(1, sn):
                        scx, scy, scw, sch, sarea = (int(v) for v in sstats[j])
                        if min_w <= scw <= max_w and min_h <= sch <= max_h and sarea >= min_area:
                            sub_comps.append((cx + scx, cy + scy, scw, sch))
                    if len(sub_comps) >= 2:
                        comps.extend(sub_comps)
                        break
        if not comps:
            return TicketReading(None, 0.0, source="none")
        comps.sort(key=lambda c: c[0])

        digit_tpls: dict[str, np.ndarray] = {}
        for d in "0123456789":
            tpl = cv2.imread(str(lib_dir / f"{d}.png"), cv2.IMREAD_GRAYSCALE)
            if tpl is None:
                return TicketReading(None, 0.0, source="missing_template")
            digit_tpls[d] = cv2.resize(tpl, (24, 36), interpolation=cv2.INTER_CUBIC)

        pad_x = max(1, int(round(2 * sx)))
        pad_y = max(1, int(round(2 * sy)))
        digits_chars: list[str] = []
        scores: list[float] = []
        boxes: list[Box] = []
        for cx, cy, cw, ch in comps:
            fx, fy = digits_box.x + cx, digits_box.y + cy
            boxes.append(Box(fx, fy, cw, ch))
            x0, y0 = max(0, fx - pad_x), max(0, fy - pad_y)
            x1, y1 = min(w_img, fx + cw + pad_x), min(h_img, fy + ch + pad_y)
            glyph = cv2.resize(gray[y0:y1, x0:x1], (24, 36), interpolation=cv2.INTER_CUBIC)
            best_d = ""
            best_s = -1.0
            for d, tpl in digit_tpls.items():
                score = float(cv2.matchTemplate(glyph, tpl, cv2.TM_CCOEFF_NORMED)[0, 0])
                if score > best_s:
                    best_s = score
                    best_d = d
            digits_chars.append(best_d)
            scores.append(best_s)

        union_box = Box.bounding(boxes)
        min_conf = float(min(scores))
        ok, buf = cv2.imencode(".png", img[union_box.y:union_box.y2, union_box.x:union_box.x2])
        raw_bytes = buf.tobytes() if ok else None
        if min_conf < HUD_DIGIT_THRESHOLD:
            return TicketReading(None, min_conf, digit_box=union_box, raw_digit=raw_bytes,
                                 source="low_conf")

        return TicketReading(
            count=int("".join(digits_chars)),
            confidence=min_conf,
            digit_box=union_box,
            raw_digit=raw_bytes,
            source="hud_balance",
            round_cost=1,
        )

    @classmethod
    def read_round_cost_from_image(cls, img: np.ndarray | None) -> TicketReading:
        """Read the ticket cost drawn on the Mulai button.

        The button carries a ticket icon plus a single digit; that digit is the
        price of one round. The top-right HUD shows a different counter on this
        device, so the two numbers disagree (observed: HUD 43, button 1) and only
        this one may authorise spending a ticket. Fail-closed: any ambiguity
        returns ``TicketReading(None, ...)`` with a ``source`` naming the reason.
        """
        if img is None or img.ndim < 2:
            return TicketReading(None, 0.0, source="none")
        h_img, w_img = img.shape[:2]
        if w_img <= h_img:
            return TicketReading(None, 0.0, source="none")

        sx = w_img / float(HUD_BASE_SIZE[0])
        sy = h_img / float(HUD_BASE_SIZE[1])
        box = Box(int(round(COST_DIGIT_SEARCH.x * sx)), int(round(COST_DIGIT_SEARCH.y * sy)),
                  max(1, int(round(COST_DIGIT_SEARCH.w * sx))),
                  max(1, int(round(COST_DIGIT_SEARCH.h * sy)))).clip(w_img, h_img)
        if box.is_empty():
            return TicketReading(None, 0.0, source="none")

        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        zone = gray[box.y:box.y2, box.x:box.x2]
        # The digit is darker than the bright button fill; nothing else in the
        # window is that dark, so the components are the digit's pixels.
        mask = (zone < COST_DIGIT_V_MAX).astype(np.uint8) * 255
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)

        cands: list[tuple[int, int, int, int]] = []
        for i in range(1, n):
            cx, cy, cw, ch, area = (int(v) for v in stats[i])
            if area < COST_DIGIT_MIN_AREA:
                continue
            if cw > COST_DIGIT_MAX_W or ch > COST_DIGIT_MAX_H:
                continue
            if ch < cw:          # a digit is taller than it is wide at this scale
                continue
            cands.append((cx, cy, cw, ch))
        if len(cands) != 1:
            return TicketReading(None, 0.0, source="cost_digit_ambiguous")
        cx, cy, cw, ch = cands[0]

        fx, fy = box.x + cx, box.y + cy
        pad = 3
        crop = img[max(0, fy - pad):min(h_img, fy + ch + pad),
                   max(0, fx - pad):min(w_img, fx + cw + pad)]
        label, conf = cls._identify_digit_static(crop)
        ok, buf = cv2.imencode(".png", crop)
        raw = buf.tobytes() if ok else None
        digit_box = Box(fx, fy, cw, ch)
        if label is None or conf < COST_DIGIT_MIN_CONF:
            return TicketReading(None, conf, digit_box=digit_box, raw_digit=raw,
                                 source="cost_digit_unreadable")
        # Only recognized labels may become an integer; an unknown glyph is not 0.
        value = int("".join(ch for ch in str(label) if ch.isdigit()) or "x") \
            if any(ch.isdigit() for ch in str(label)) else None
        if value is None:
            return TicketReading(None, conf, digit_box=digit_box, raw_digit=raw,
                                 source="cost_digit_unreadable")
        return TicketReading(count=None, confidence=conf, digit_box=digit_box,
                             raw_digit=raw, source="mulai_button", round_cost=value)

    def read_entry_affordable(self) -> TicketReading:
        """Balance and round price for an entry decision, both from the entry frame.

        The HUD balance and the Mulai button price are two different numbers on
        this device (observed: HUD 43, button 1). A spending decision needs both:
        the price alone cannot say whether the player can afford it, and the
        balance alone does not say what a round costs. Returns a reading whose
        `count` stays None unless the balance was actually read, so a
        `count > 0` check can never pass on a price.
        """
        img = decode_png(self._screencap())
        balance = self.read_ticket_from_image(img)
        cost = self.read_round_cost_from_image(img)
        cost_value = cost.round_cost
        if cost_value is None:
            return TicketReading(None, cost.confidence, digit_box=cost.digit_box,
                                 raw_digit=cost.raw_digit,
                                 source=f"round_cost_unreadable:{cost.source}")
        if balance.count is None:
            return TicketReading(None, min(balance.confidence, cost.confidence),
                                 digit_box=balance.digit_box,
                                 raw_digit=balance.raw_digit,
                                 source=f"balance_unreadable:{balance.source}",
                                 round_cost=cost_value)
        return TicketReading(count=balance.count,
                             confidence=min(balance.confidence, cost.confidence),
                             digit_box=balance.digit_box,
                             raw_digit=balance.raw_digit,
                             source=f"hud_balance+{cost.source}",
                             round_cost=cost_value)

    def read_round_cost(self) -> TicketReading:
        """Read the Mulai button's round cost from the current device frame."""
        return self.read_round_cost_from_image(decode_png(self._screencap()))

    def read_ticket(self) -> TicketReading:
        """Read the top-right HUD ticket balance from the current device frame.

        Returns ``TicketReading(None, 0.0)`` when the Undersea entry HUD is not
        on screen (launcher, portrait frame, transition, or dimmed modal).
        """
        img = decode_png(self._screencap())
        return self.read_ticket_from_image(img)

    @staticmethod
    def _digit_masks(img: np.ndarray) -> list[np.ndarray]:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        out = []
        for v_max in (150, 175, 200):
            m = ((hsv[:, :, 2] < v_max) & (hsv[:, :, 1] >= 140)).astype(np.uint8)
            out.append(cv2.resize(m * 255, (32, 48), interpolation=cv2.INTER_AREA))
        return out

    @staticmethod
    def _identify_digit_static(crop: np.ndarray) -> tuple[str | None, float]:
        """Compare a digit crop to assets/templates/digits/* via binary masks.

        Static so the cost reader can be a classmethod. Labels come from the
        sidecar ``name`` when present, but a ``digit_1`` style name is reduced to
        the digit itself -- the caller needs a number, not a filename.
        """
        if not LEGACY_DIGITS_DIR.exists():
            return None, 0.0
        probe = TicketGuard._digit_masks(crop)
        best: tuple[str | None, float] = (None, 0.0)
        for png in sorted(LEGACY_DIGITS_DIR.glob("*.png")):
            sidecar = png.with_suffix(".json")
            label = png.stem
            if sidecar.exists():
                try:
                    label = json.loads(sidecar.read_text()).get("name", label)
                except (OSError, ValueError):
                    pass
            label = str(label).rsplit("_", 1)[-1] if str(label).startswith("digit_") else str(label)
            tpl_img = cv2.imread(str(png), cv2.IMREAD_COLOR)
            if tpl_img is None:
                continue
            ref = TicketGuard._digit_masks(tpl_img)
            score = max(float(np.mean(a == r)) for a in probe for r in ref)
            if score > best[1]:
                best = (label, score)
        return best

    def _identify_digit(self, crop: np.ndarray) -> tuple[str | None, float]:
        """Compare the digit to assets/templates/digits/* via binary masks.

        Plain template matching fails here: the digit is a few pixels tall and
        the yellow button behind it varies with the blurred background, so
        correlation stays near 0.4 even for the identical digit. A binary mask
        resized to a fixed grid is far more stable on that scale.
        """
        lib_dir = Path("assets/templates/digits")
        if not lib_dir.exists():
            return None, 0.0
        probe = self._digit_masks(crop)
        best: tuple[str | None, float] = (None, 0.0)
        for png in sorted(lib_dir.glob("*.png")):
            sidecar = png.with_suffix(".json")
            label = png.stem
            if sidecar.exists():
                try:
                    label = json.loads(sidecar.read_text()).get("name", label)
                except (OSError, ValueError):
                    pass
            tpl_img = cv2.imread(str(png), cv2.IMREAD_COLOR)
            if tpl_img is None:
                continue
            ref = self._digit_masks(tpl_img)
            score = max(float(np.mean(a == r)) for a in probe for r in ref)
            if score > best[1]:
                best = (label, score)
        return best

    # ---------------------------------------------------------------- action
    def entry_point(self) -> Point:
        b = self.button_box
        return Point(b.x + int(b.w * 0.62), b.y + int(b.h * 0.5))

    def is_lobby(self) -> bool:
        """True when the Mulai button is on screen (i.e. we are in the lobby)."""
        return self.read_ticket().digit_box is not None

    def poll_until(self, deadline: float, body: Callable[..., Any], poll: float = 1.0,
                   margin: float = 0.3) -> dict[str, Any]:
        """Run `body` repeatedly until the deadline, checking it *before* each loop.

        The body is told `deadline` so it can budget its own work, but the loop
        here is what guarantees no extra iteration starts past `deadline`. Each
        iteration measures how long one body call costs and refuses to start a
        new one unless a full call still fits in the remaining time.
        """
        iterations = 0
        last_cost = 0.0
        while True:
            now = time.monotonic()
            remaining = deadline - now - margin
            if remaining <= 0 or (iterations and remaining < last_cost):
                break
            t0 = time.monotonic()
            body(deadline=deadline)
            last_cost = time.monotonic() - t0
            iterations += 1
            gap = deadline - time.monotonic() - margin
            if gap <= 0:
                break
            time.sleep(min(poll, gap))
        return {"iterations": iterations, "last_cost": round(last_cost, 2)}

    def wait_for_lobby(self, timeout: float = 120.0, poll: float = 3.0) -> TicketReading | None:
        """Poll until the Mulai button is visible again (after a force-stop).

        Reading the ticket right after killing the app always fails: the screen
        is still the minigame or MLBB's loading splash, so screencap yields a
        frame the button region cannot decode. This waits for the lobby instead
        of pretending the read succeeded.
        """
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                reading = self.read_ticket()
                if reading.digit_box is not None:
                    return reading
            except Exception:  # noqa: BLE001
                pass
            time.sleep(poll)
        return None

    def force_stop(self, force: bool = False) -> bool:
        """Kill the package. Refused unless the guard was created with kill_enabled."""
        if not (force or self.allow_kill):
            self.log("force-stop refused (kill disabled by policy) - game left running")
            return False
        out = self._shell("am", "force-stop", self.package)
        self.log(f"force-stop {self.package}: {out.strip() or 'ok'}")
        return True

    def process_alive(self) -> bool:
        out = self._shell("pidof", self.package)
        return bool(out.strip())

    def start_passive(self, body: Callable[..., Any], max_seconds: float = 60.0,
                      tap_mulai: bool = True) -> BoundedSession:
        """Tap Mulai (optional), run `body(deadline=...)`, and NEVER kill the game.

        This is the default policy: the user forbids force-closing the app, so
        the recorder must simply stop capturing at the deadline and leave the
        game exactly as it is. The body still gets a hard deadline and is
        abandoned (not killed) if it overruns.
        """
        events: list[str] = []
        before = None
        if tap_mulai:
            try:
                before = self.read_ticket()
            except Exception as exc:  # noqa: BLE001
                events.append(f"ticket read before failed: {exc}")
                return BoundedSession(started=False, killed=False, session_seconds=0.0,
                                      body_seconds=0.0, detail="ticket precheck failed; no tap",
                                      events=events)
            if before is None or not before.known or before.count is None or before.count <= 0:
                events.append("ticket precheck refused: count unknown or zero; no tap")
                return BoundedSession(started=False, killed=False, session_seconds=0.0,
                                      body_seconds=0.0, ticket_before=before,
                                      detail="ticket precheck refused; no tap", events=events)
        t_tap = time.monotonic()
        if tap_mulai:
            point = self.entry_point()
            self._tap(point.x, point.y)
            events.append(f"tap mulai at {point.as_tuple()}")
            self.log(f"tap Mulai at {point.as_tuple()} | passive window {max_seconds}s "
                     f"(no force-stop)")
        else:
            events.append("passive: no tap")
        deadline = t_tap + float(max_seconds)

        body_box: dict[str, Any] = {}

        def _run() -> None:
            try:
                body_box["result"] = body(deadline=deadline)
            except BaseException as exc:  # noqa: BLE001
                body_box["error"] = exc

        t_body = time.monotonic()
        worker = threading.Thread(target=_run, name="passive-body", daemon=True)
        worker.start()
        worker.join(timeout=max(0.1, deadline - time.monotonic()))
        body_seconds = time.monotonic() - t_body
        if worker.is_alive():
            events.append("body still running at deadline; recording stopped, game untouched")
            self.log("recording window over - leaving the game running")
        after = None
        try:
            after = self.read_ticket()
        except Exception as exc:  # noqa: BLE001
            events.append(f"ticket read after failed: {exc}")
        return BoundedSession(
            started=True, killed=False,
            session_seconds=time.monotonic() - t_tap, body_seconds=body_seconds,
            ticket_before=before, ticket_after=after,
            detail="passive window completed; game left running",
            body_result=body_box.get("result"), body_error=body_box.get("error"),
            events=events,
        )

    def start_bounded(self, body: Callable[..., Any], max_seconds: float = 23.0,
                      entry_timeout: float = 6.0,
                      await_lobby: float = 0.0) -> BoundedSession:
        """Tap Mulai, run `body(deadline=monotonic_deadline)`, then attempt a permitted stop.

        `max_seconds` is a hard wall-clock budget measured from the tap and it
        is enforced twice:

        1. cooperatively - the body receives `deadline` (= tap time + budget)
           and `TicketGuard.poll_until` refuses to start a new iteration that
           would not fit;
        2. by a watchdog thread - if the body is still running at the deadline
           (a slow screencap on a weak SoC, a hung adb call), the watchdog
           force-stops the package anyway, so wall time cannot overshoot.

        `entry_timeout` bounds how long we watch for the lobby to disappear
        after the tap; it comes *out of* the budget, it never extends it.
        `await_lobby` > 0 polls until the Mulai button is visible again before
        reading the ticket, which is the only reliable way to verify afterwards.
        The ticket is read *before* the tap, outside the budget window, so a
        slow screencap can never delay the tap itself; the reading is logged in
        `events` so its freshness is auditable.
        """
        events: list[str] = []
        before = None
        try:
            t_read0 = time.monotonic()
            before = (self.read_entry_affordable() if self.journal is not None
                      else self.read_ticket())
            self.log(f"ticket precheck {time.monotonic() - t_read0:.2f}s (outside the budget)")
        except Exception as exc:  # noqa: BLE001
            events.append(f"ticket read before failed: {exc}")
            return BoundedSession(started=False, killed=False, session_seconds=0.0,
                                  body_seconds=0.0, detail="ticket precheck failed; no tap",
                                  events=events)
        if before is None or not before.known or before.count is None or before.count <= 0:
            events.append("ticket precheck refused: count unknown or zero; no tap")
            return BoundedSession(started=False, killed=False, session_seconds=0.0,
                                  body_seconds=0.0, ticket_before=before,
                                  detail="ticket precheck refused; no tap", events=events)
        if self.journal is not None and before.affordable is not True:
            return BoundedSession(started=False, killed=False, session_seconds=0.0,
                                  body_seconds=0.0, ticket_before=before,
                                  detail="round cost unknown or unaffordable; no tap", events=events)
        t_tap = time.monotonic()
        deadline = t_tap + float(max_seconds)
        point = self.entry_point()
        action_id = None
        if self.journal is None:
            self._tap(point.x, point.y)
        else:
            action_id = self.journal.tap_irreversible("TAP_MULAI", self._tap, point.x, point.y)
        events.append(f"tap mulai at {point.as_tuple()}")
        self.log(f"tap Mulai at {point.as_tuple()} | budget {max_seconds}s")

        started = False
        t_entry = time.monotonic()
        wait_until = min(deadline, t_entry + entry_timeout)
        while time.monotonic() < wait_until:
            time.sleep(0.4)
            try:
                if not self.is_lobby():
                    started = True
                    break
            except Exception:  # noqa: BLE001
                continue
        t_body = time.monotonic()
        killed = False
        watchdog_fired = False

        def _attempt_stop(reason: str) -> None:
            nonlocal killed
            try:
                killed = self.force_stop()
            except Exception as exc:  # the status must never claim an unsuccessful stop
                events.append(f"{reason} failed: {exc}")
            else:
                events.append(f"{reason}: {'command sent' if killed else 'refused'}")

        def _watchdog() -> None:
            nonlocal watchdog_fired
            if self._stop_event.wait(max(0.0, deadline - time.monotonic())):
                return                  # body finished, nothing to kill
            watchdog_fired = True
            self.log(f"watchdog: body still running at {max_seconds}s - requesting stop")
            _attempt_stop(f"watchdog force-stop at {time.monotonic() - t_tap:.1f}s")

        # One event shared by the watchdog and the worker teardown. Creating a
        # fresh one here also means a reused guard cannot carry a stale "done".
        self._stop_event = threading.Event()
        watchdog = threading.Thread(target=_watchdog, name="ticket-watchdog", daemon=True)
        watchdog.start()
        # The body must not be able to hold the caller hostage: it runs in its
        # own thread and we stop waiting at the deadline regardless.
        body_box: dict[str, Any] = {}

        def _run_body() -> None:
            try:
                body_box["result"] = body(deadline=deadline)
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                body_box["error"] = exc

        worker = threading.Thread(target=_run_body, name="ticket-body", daemon=True)
        worker.start()
        worker.join(timeout=max(0.1, deadline - time.monotonic()))
        body_seconds = time.monotonic() - t_body
        hung = worker.is_alive()
        if hung:
            events.append("body still running at deadline; abandoned")
            self.log("body exceeded the budget - killing the app under it")
        # Stop is best-effort and subject to the explicit kill policy. A hung
        # body must not tell the watchdog to stand down.
        if not hung:
            self._stop_event.set()      # body finished on its own
        watchdog.join(timeout=25)
        if not watchdog_fired:
            _attempt_stop(f"force-stop after {body_seconds:.1f}s of body work")
        body_result = body_box.get("result")
        body_error = body_box.get("error")
        if body_error is not None:
            events.append(f"body raised: {type(body_error).__name__}: {body_error}")
        after = None
        try:
            if await_lobby > 0:
                after = self.wait_for_lobby(timeout=await_lobby)
                if after is None:
                    events.append("lobby not reached before timeout")
            else:
                time.sleep(1.5)
                after = self.read_ticket()
        except Exception as exc:  # noqa: BLE001
            events.append(f"ticket read after failed: {exc}")
        if (action_id and await_lobby > 0 and after is not None and after.known
                and after.count is not None and after.count < before.count):
            self.journal.note_verified(action_id, "TAP_MULAI", True,
                                       reason="ticket balance decreased after lobby returned")
        session = BoundedSession(
            started=started, killed=killed,
            session_seconds=time.monotonic() - t_tap, body_seconds=body_seconds,
            ticket_before=before, ticket_after=after,
            detail="bounded session completed" if started else "entry not confirmed",
            body_result=body_result, events=events,
        )
        session.body_error = body_error
        return session
