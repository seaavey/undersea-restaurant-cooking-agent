"""GameNavigator: drive MLBB from the home screen to the Undersea entry screen.

Every state is decided from a real screenshot, and every tap is issued at the
centre of a *matched template box* whose geometry is then re-validated against
the template's own calibration box -- never at a hand-guessed coordinate.

Evidence behind each signal (measured on the itel P661N, 1612x720)
---------------------------------------------------------------
``nav:gameplay_clock``   session clock badge, top centre (661,3,52,52).
                         Gameplay frames of rec-20261122-124750 score
                         0.949-1.000; the Undersea entry page and every lobby
                         frame score <=0.525. Present only inside the minigame.
``button:mulai``         the yellow "Mulai" segment of the bottom-right bar.
                         Scores 0.856 on the live entry page, 1.000 on the
                         archived reference frame (button art changed between
                         captures, hence the lower live score).
``nav:event``            Event button in the main-lobby left rail (70,300,78,88).
                         Scores 0.999-1.000 on the lobby, <=0.381 elsewhere.
                         NOTE: correlation is brightness invariant, so it also
                         scores 0.999 *behind a popup* -- see ``popup_visible``
                         below, which is why the lobby verdict needs both.
``nav:popup_close``      circular X on an event popup (1376,25,68,68).
                         Scores 1.000 on a real popup, <=0.611 on clean
                         screens. Gate is 0.85.

Two truths this module keeps rather than "fixes":

* The 2026 event build routes the main-lobby "Event" button straight to the
  Restoran Bawah Laut page, so ``EVENT_MENU`` and ``UNDERSEA_RESTAURANT`` are
  observed as the *same* screen. Both states exist because the transition is
  still checked independently; the navigator reports which one it proved.
* Navigating to the entry screen is not consent to start a round. The "Mulai"
  tap costs a ticket, so it is refused unless ``allow_ticket_spend`` is set by
  an explicit caller decision. Navigation success and gameplay success are
  reported as separate verdicts.

Fail-closed rules: unknown screen, failed transition, exhausted attempts, or a
timeout all stop the run and report ``status="unknown_screen"`` /
``"failed"``. The navigator never retries a blind tap on an unrecognised frame.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .geometry import CoordinateError, FrameMapper
from .screen_capture import decode_png, diff_score, encode_png, frame_image
from .types import Box, Point

# --------------------------------------------------------------------- states
APP_CLOSED = "APP_CLOSED"
APP_LAUNCHING = "APP_LAUNCHING"
LOBBY = "LOBBY"
EVENT_MENU = "EVENT_MENU"
UNDERSEA_RESTAURANT = "UNDERSEA_RESTAURANT"
ENTRY_SCREEN = "ENTRY_SCREEN"
GAMEPLAY_CONFIRMED = "GAMEPLAY_CONFIRMED"
INVITE_POPUP = "INVITE_POPUP"
ROUND_END = "ROUND_END"

ORDER = [APP_CLOSED, APP_LAUNCHING, LOBBY, EVENT_MENU, UNDERSEA_RESTAURANT,
         ENTRY_SCREEN, GAMEPLAY_CONFIRMED]

PACKAGE = "com.mobile.legends"
LAUNCH_ACTIVITY = "com.moba.unityplugin.MobaGameUnityActivity"


@dataclass
class Signal:
    """One template reading, with the geometry needed to justify a tap."""

    name: str
    confidence: float = 0.0
    box: Box | None = None
    source_box: Box | None = None
    tap_box: Box | None = None
    allowed_region: Box | None = None
    calibration_size: tuple[int, int] = (0, 0)
    threshold: float = 0.80
    patch_mean: float = -1.0

    @property
    def passed(self) -> bool:
        return self.confidence >= self.threshold

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "confidence": round(float(self.confidence), 3),
            "threshold": self.threshold,
            "passed": self.passed,
            "patch_mean": round(float(self.patch_mean), 1),
            "box": self.box.as_tuple() if self.box else None,
        }


@dataclass
class Step:
    """One decision the navigator took, with the evidence behind it."""

    index: int
    state_before: str
    state_after: str
    action: str
    reason: str
    confidence: float = 0.0
    point: tuple[int, int] | None = None
    tapped: bool = False
    changed: bool = False
    diff: float = 0.0
    timestamp: float = 0.0
    before_shot: str = ""
    after_shot: str = ""
    signals: dict[str, float] = field(default_factory=dict)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "state_before": self.state_before,
            "state_after": self.state_after,
            "action": self.action,
            "reason": self.reason,
            "confidence": round(float(self.confidence), 3),
            "point": self.point,
            "tapped": self.tapped,
            "changed": self.changed,
            "diff": round(float(self.diff), 2),
            "timestamp": round(float(self.timestamp), 3),
            "before_shot": self.before_shot,
            "after_shot": self.after_shot,
            "signals": {k: round(float(v), 3) for k, v in self.signals.items()},
            "error": self.error,
        }


@dataclass
class NavResult:
    status: str                 # reached | failed | unknown_screen | stopped | entry_ready | no_tickets
    final_state: str
    reached: bool = False
    steps: list[Step] = field(default_factory=list)
    detail: str = ""
    ticket_spent: bool = False
    gameplay_proven: bool = False
    jev_diagnosis: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "final_state": self.final_state,
            "reached": self.reached,
            "detail": self.detail,
            "ticket_spent": self.ticket_spent,
            "gameplay_proven": self.gameplay_proven,
            "jev_diagnosis": self.jev_diagnosis,
            "steps": [s.as_dict() for s in self.steps],
        }


def _as_log_fn(logger):
    """Accept either a stdlib Logger or a ``fn(kind, payload)`` callable.

    main.py passes a ``logging.Logger``; tests pass a lambda. A Logger is not
    callable, and calling it crashed a live run *after* the tap had already been
    sent -- the run reached the Undersea page and then lost its own evidence.
    """
    if logger is None:
        return lambda *a, **k: None
    if callable(logger):
        return logger

    def _log(kind, payload=None):
        try:
            logger.info("%s %s", kind, payload if payload is not None else "")
        except Exception:  # noqa: BLE001 - logging must never break navigation
            pass

    return _log


def _patch_mean(img, box: Box) -> float:
    """Mean grayscale brightness of a matched patch, or -1.0 if it cannot be read.

    Used to tell a clean lobby from a lobby dimmed by an event popup: template
    correlation is brightness invariant, so the same button correlates ~0.999
    through the overlay while its pixels go from ~95 to ~16.
    """
    try:
        import cv2

        h, w = img.shape[:2]
        r = box.clip(w, h)
        if r.is_empty():
            return -1.0
        crop = img[r.y:r.y2, r.x:r.x2]
        if crop.size == 0:
            return -1.0
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
        return float(gray.mean())
    except Exception:  # noqa: BLE001 - a brightness hint must never break a run
        return -1.0


class GameNavigator:
    """Screenshot-driven state machine: home screen -> Undersea entry -> gameplay."""

    def __init__(
        self,
        controller,
        capture,
        engine,
        config: dict[str, Any] | None = None,
        logger=None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        shot_dir: str | Path | None = None,
        forbidden: list[Box] | None = None,
        focus_reader: Callable[[], str] | None = None,
        launcher: Callable[[], None] | None = None,
        visual_advisor: Any = None,
        ticket_reader: Callable[[], Any] | None = None,
        journal: Any | None = None,
    ):
        cfg = config or {}
        self.controller = controller
        self.capture = capture
        self.engine = engine
        self.logger = _as_log_fn(logger)
        self.clock = clock
        self.sleep = sleep
        self.shot_dir = Path(shot_dir) if shot_dir else None
        # One subdirectory per run: a crashed run must not overwrite the
        # before/after pair of the run that follows it.
        self._run_stamp = time.strftime("%Y%m%d-%H%M%S")
        self.shot_dir = (self.shot_dir / self._run_stamp) if self.shot_dir else None
        if self.shot_dir:
            self.shot_dir.mkdir(parents=True, exist_ok=True)
        self.forbidden = list(forbidden or [])
        self.focus_reader = focus_reader or self._default_focus
        self.launcher = launcher or self._default_launch
        self.visual_advisor = visual_advisor
        self.ticket_reader = ticket_reader

        # thresholds -- each one sits in the measured gap between screen classes
        self.thresholds = {
            # The badge is rendered a few pixels larger on this event build;
            # measured post-entry frames score 0.849 at 1.05x while 1.0x only
            # reaches 0.799. Include the adjacent size variant without changing
            # the calibrated screen location.
            "nav:gameplay_clock": float(cfg.get("clock_threshold", 0.85)),
            # The session clock badge tints by session art (white face vs pink
            # face). Each variant scores ~1.0 on its own art and <=0.82 on the
            # other, so either one passing the gate means gameplay.
            "nav:gameplay_clock_pink": float(cfg.get("clock_threshold", 0.85)),
            "button:mulai": float(cfg.get("mulai_threshold", 0.80)),
            "nav:event": float(cfg.get("event_threshold", 0.95)),
            "nav:popup_close": float(cfg.get("popup_threshold", 0.85)),
            # The lobby popups ship at least two different close-control arts:
            # a plain white X ("PROMO WAKTU TERBATAS") and a circular purple X
            # (Avatar overlay). One template per art, both gated at 0.85.
            "nav:popup_close_promo": float(cfg.get("popup_threshold", 0.85)),
            # Event hub ("Bulan Penuh Keseruan"): the bottom 'Restoran Bawah
            # Laut' card. Measured 0.994 on the hub vs <=0.397 on both measured
            # lobby frames, so 0.80 sits far inside the gap.
            "nav:event_resto": float(cfg.get("event_resto_threshold", 0.80)),
            # Left-sidebar tab for Restoran Bawah Laut (used when another
            # event sub-tab like 'Tantangan Card Brawl' opened by default).
            "nav:event_resto_tab": float(cfg.get("event_resto_tab_threshold", 0.85)),
            # Friend invite modal ("Dari Saudara") 'Tolak' button.
            "nav:invite_decline": float(cfg.get("invite_threshold", 0.85)),
            # Round-end "Tagihan" clipboard 'Konfirmasi' button.
            "nav:round_confirm": float(cfg.get("round_confirm_threshold", 0.85)),
        }
        self.settle = float(cfg.get("settle_seconds", 1.2))
        self.lobby_settle = float(cfg.get("lobby_settle_seconds", 0.0))
        self.transition_timeout = float(cfg.get("transition_timeout", 25.0))
        self.launch_timeout = float(cfg.get("launch_timeout", self.transition_timeout))
        # Matched-Event-button brightness below which the lobby is dimmed by an
        # event popup. Measured: 95.2 clean vs 16.2 behind the overlay.
        self.dimmed_patch_below = float(cfg.get("dimmed_patch_below", 55.0))
        self.poll_interval = float(cfg.get("poll_interval", 0.9))
        self.max_steps = int(cfg.get("max_steps", 12))
        self.max_popup_closes = int(cfg.get("max_popup_closes", 6))
        self.change_threshold = float(cfg.get("frame_diff_threshold", 2.0))
        # Explicit caller decision. Navigation alone never spends a ticket.
        self.allow_ticket_spend = bool(cfg.get("allow_ticket_spend", False))
        self.dry_run = bool(cfg.get("dry_run", True))
        #: Durable journal for the irreversible navigation gestures.
        #:
        #: `TAP_MULAI` and `CONFIRM_ROUND_END` are issued HERE, not by ActionExecutor,
        #: and measured on the first live round they were the only gestures that spent a
        #: ticket — yet neither reached the journal, because the navigator had none. The
        #: whole point of the journal is that a ticketed tap is written down before it is
        #: sent, so leaving the navigator out meant the durability work protected the
        #: serves and not the purchase.
        self.journal = journal
        self._journal_seq = 0

        self._stop = False
        self._steps: list[Step] = []
        self._shot_index = 0

    # --------------------------------------------------------------- helpers
    def emergency_stop(self) -> None:
        self._stop = True
        self.logger("navigator", {"event": "emergency_stop"})

    def _default_focus(self) -> str:
        try:
            out = self.controller.shell("dumpsys", "window")
        except Exception:
            return ""
        for line in out.splitlines():
            if "mCurrentFocus" in line:
                return line.strip()
        return ""

    def _default_launch(self) -> None:
        self.controller.shell(
            "monkey", "-p", PACKAGE, "-c", "android.intent.category.LAUNCHER", "1"
        )

    def _app_foreground(self) -> bool:
        focus = self.focus_reader() or ""
        return PACKAGE in focus

    def _save(self, png: Any, tag: str) -> str:
        """Persist a frame as PNG for the audit trail.

        Accepts bytes OR a decoded array. A streaming provider returns an empty
        `png` with the pixels in `bgr`, so writing `png` blindly produced
        0-byte screenshot files — an audit trail that looks present and proves
        nothing. Arrays are encoded here (once, off the tick path).
        """
        if not self.shot_dir:
            return ""
        if png is None:
            return ""
        if not isinstance(png, (bytes, bytearray)):
            # A decoded array: encode it, or skip the shot rather than write junk.
            try:
                png = encode_png(png)
            except Exception:
                return ""
        if not png:
            return ""
        self._shot_index += 1
        path = self.shot_dir / f"{self._shot_index:03d}_{tag}.png"
        try:
            path.write_bytes(png)
            return str(path)
        except OSError:
            return ""

    def _read_signal(self, img, name: str) -> Signal:
        """Match one template and carry its calibration geometry along."""
        template = self.engine.library.templates.get(name)
        threshold = self.thresholds.get(name, 0.80)
        if template is None:
            return Signal(name=name, threshold=threshold)
        source_box = tap_box = allowed_region = None
        calibration_size = (0, 0)
        try:
            meta_path = template.path.with_suffix(".json")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("source_box"):
                source_box = Box.from_any(meta["source_box"])
            if meta.get("tap_box"):
                tap_box = Box.from_any(meta["tap_box"])
            if meta.get("allowed_region"):
                allowed_region = Box.from_any(meta["allowed_region"])
            calibration_size = tuple(meta.get("calibration_size", (0, 0)))
            # The configured threshold is the governing value, not the sidecar's.
            # A sidecar `threshold` was overriding `navigator.mulai_threshold`
            # silently, and the two disagreed: config said 0.80, the button:mulai
            # sidecar said 0.85. Measured on every saved navigator capture with
            # the hub's own card as the label (`nav:event_resto` 0.958-1.000 on
            # hubs, <0.5 on entry pages):
            #     HUB   n=16  button:mulai 0.411-0.436
            #     ENTRY n=53  button:mulai 0.829-0.960
            # so 0.85 rejected 10 of 53 real entry pages while 0.80 rejects none
            # and still clears the hub band by 0.39. A rejected entry page fell
            # through to the sidebar-tab branch, was classified EVENT_MENU, and
            # the run died with "no untried Event Hub target left on EVENT_MENU"
            # while standing on the entry page (ticket unspent).
            #
            # Geometry (source_box, tap_box, allowed_region, calibration_size)
            # still comes from the sidecar: that is calibration, not policy.
            threshold = threshold if threshold is not None else float(
                meta.get("threshold", threshold))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        hits = self.engine.detect(img, name, threshold=threshold)
        if not hits:
            return Signal(name=name, threshold=threshold,
                          source_box=source_box, tap_box=tap_box,
                          allowed_region=allowed_region,
                          calibration_size=calibration_size)
        best = max(hits, key=lambda h: h.confidence)
        patch_mean = -1.0
        if best.box is not None:
            patch_mean = _patch_mean(img, best.box)
        return Signal(name=name, confidence=best.confidence, box=best.box,
                      source_box=source_box, tap_box=tap_box,
                      allowed_region=allowed_region,
                      calibration_size=calibration_size,
                      threshold=threshold, patch_mean=patch_mean)

    def observe(self, img) -> tuple[str, dict[str, Signal]]:
        """Classify the current screen from template evidence only."""
        signals = {name: self._read_signal(img, name) for name in self.thresholds}
        invite = signals["nav:invite_decline"]
        round_confirm = signals["nav:round_confirm"]
        clock = max((signals["nav:gameplay_clock"], signals["nav:gameplay_clock_pink"]),
                    key=lambda s: s.confidence)
        mulai = signals["button:mulai"]
        event = signals["nav:event"]
        # The event hub's own 'Restoran Bawah Laut' card. Checked before the
        # clock: the hub is a different screen from both lobby and entry page.
        event_resto = signals["nav:event_resto"]
        # Either close-control art counts as "a popup is open".
        popup = max((signals["nav:popup_close"], signals["nav:popup_close_promo"]),
                    key=lambda s: s.confidence)

        # Ordered from most specific / modal-blocking to least.
        # 1. Friend invite modal ('Dari Saudara') dims the Undersea page so
        #    button:mulai still matches ~0.886 behind it; Tolak must win first.
        # 2. Regular X-closed popups win over dimmed lobby nav:event (~0.999).
        # 3. Round-end 'Tagihan' clipboard shows a darkened clock (~0.797), so
        #    Konfirmasi must win before clock.
        if invite.passed:
            return INVITE_POPUP, signals
        if popup.passed:
            return "POPUP", signals
        if round_confirm.passed:
            return ROUND_END, signals
        if clock.passed:
            return GAMEPLAY_CONFIRMED, signals
        # The highlighted sidebar tab stays visible on the restaurant entry
        # page; it is navigation chrome, not evidence that the event hub is open.
        # The measured Mulai control is the discriminative entry-page signal and
        # must win when both templates match the same screen.
        if mulai.passed:
            return UNDERSEA_RESTAURANT, signals
        if event_resto.passed:
            return EVENT_MENU, signals
        if event.passed and 0.0 <= event.patch_mean < self.dimmed_patch_below:
            return "POPUP", signals
        if mulai.passed:
            return UNDERSEA_RESTAURANT, signals
        if event.passed:
            return LOBBY, signals
        if signals["nav:event_resto_tab"].passed:
            return EVENT_MENU, signals
        return "UNKNOWN", signals

    # ----------------------------------------------------------------- gates
    @staticmethod
    def _resolve_tap_point(signal: Signal, width: int, height: int) -> Point | None:
        if signal.tap_box is not None and min(signal.calibration_size) > 0:
            cal_w, cal_h = signal.calibration_size
            sx, sy = width / float(cal_w), height / float(cal_h)
            scaled = Box(int(signal.tap_box.x * sx), int(signal.tap_box.y * sy),
                         int(signal.tap_box.w * sx), int(signal.tap_box.h * sy))
            return scaled.center
        if signal.box is not None:
            return signal.box.center
        return None

    def _validate_tap(self, signal: Signal, img, width: int, height: int) -> tuple[bool, str]:
        """Fail-closed geometry validation before any input is sent."""
        if signal.box is None:
            return False, "signal has no matched box"
        if width <= 0 or height <= 0:
            return False, "invalid frame dimensions"
        # The matched box must sit where calibration says this control lives.
        if signal.source_box is None or min(signal.calibration_size) <= 0:
            return False, "template lacks calibration geometry; tap refused"
        cal_w, cal_h = signal.calibration_size
        sx, sy = width / float(cal_w), height / float(cal_h)
        expected = Box(int(signal.source_box.x * sx), int(signal.source_box.y * sy),
                       int(signal.source_box.w * sx), int(signal.source_box.h * sy))
        match_point = signal.box.center
        if signal.allowed_region is not None:
            allowed = Box(int(signal.allowed_region.x * sx), int(signal.allowed_region.y * sy),
                          int(signal.allowed_region.w * sx), int(signal.allowed_region.h * sy))
            if not (allowed.x <= match_point.x < allowed.x2 and
                    allowed.y <= match_point.y < allowed.y2):
                return False, (f"matched centre {match_point.as_tuple()} outside "
                               f"allowed region {allowed.as_tuple()}")
        else:
            tolerance = max(24, int(0.5 * max(expected.w, expected.h)))
            if abs(match_point.x - expected.center.x) > tolerance or \
                    abs(match_point.y - expected.center.y) > tolerance:
                return False, (f"matched centre {match_point.as_tuple()} is {tolerance}px+ away from "
                               f"calibrated centre {expected.center.as_tuple()}")
        point = self._resolve_tap_point(signal, width, height)
        if point is None or not (0 <= point.x < width and 0 <= point.y < height):
            return False, "tap point outside screen"
        for box in self.forbidden:
            scaled = Box(int(box.x * sx), int(box.y * sy), int(box.w * sx), int(box.h * sy))
            if scaled.x <= point.x < scaled.x2 and scaled.y <= point.y < scaled.y2:
                return False, "tap point inside forbidden region"
        return True, ""

    # ------------------------------------------------------------- transition
    def _wait_for_state(self, wanted: set[str], deadline: float) -> tuple[str, Any, bytes | None, dict]:
        """Poll until the screen reaches one of `wanted`, or the deadline passes."""
        last_state, last_img, last_png, last_signals = "UNKNOWN", None, None, {}
        while self.clock() < deadline:
            if self._stop:
                return "STOPPED", last_img, last_png, last_signals
            frame = self.capture.capture()
            # `frame_image`, not `decode_png(frame.png)`: a streaming provider
            # (scrcpy) hands over pixels in `bgr` and leaves `png` empty, so
            # decoding the bytes raised `!buf.empty()` on every frame. That made
            # the scrcpy backend unusable for navigation while the ADB backend
            # worked, and no offline test caught it.
            img = frame_image(frame)
            state, signals = self.observe(img)
            last_state, last_img, last_png, last_signals = state, img, frame.png, signals
            if state in wanted:
                return state, img, frame.png, signals
            self.sleep(self.poll_interval)
        return last_state, last_img, last_png, last_signals

    def _map_tap_point(self, point: Point, frame_size: tuple[int, int],
                       meta: dict | None) -> Point | None:
        """Map a FRAME-space point onto display space, or refuse.

        Returns the point unchanged when the frame already IS the display grid
        (the ADB backend). When the backend declares `meta["display_size"]`, the
        frame is a different grid — measured case: a 1600x720 stream for this
        device's 1612x720 screen, because the MediaCodec encoder aligns width to
        16. Tapping the raw frame centre there is a 6-12 px error, enough to miss
        a small control.

        None means the transform cannot be proven, and the caller must refuse the
        tap. `FrameMapper` is fail-closed: it raises on an aspect mismatch
        (cropping/letterboxing) rather than guessing a scale.
        """
        display = None
        if isinstance(meta, dict):
            display = meta.get("display_size")
        width, height = frame_size
        if display is None:
            # No declaration: the frame is display space. Nothing to map.
            return point
        try:
            dw, dh = int(display[0]), int(display[1])
        except (TypeError, ValueError, IndexError):
            return None
        if (width, height) == (dw, dh):
            return point
        try:
            mapper = FrameMapper(width, height, dw, dh)
            mapper.validate()
            return mapper.map_point(point)
        except CoordinateError:
            return None

    def _tap_and_verify(self, signal: Signal, state_before: str, action: str,
                        reason: str, img, png: bytes,
                        wanted: set[str], timeout: float | None = None,
                        meta: dict | None = None) -> tuple[str, str]:
        """Tap the centre of a matched box, then prove the transition."""
        height, width = img.shape[:2]
        ok, why = self._validate_tap(signal, img, width, height)
        step = Step(index=len(self._steps) + 1, state_before=state_before,
                    state_after=state_before, action=action, reason=reason,
                    confidence=signal.confidence, timestamp=time.time())
        step.signals = {k: v.confidence for k, v in
                        (self.observe(img)[1]).items()}
        step.before_shot = self._save(png if png else img, f"{state_before.lower()}_{action}")
        if not ok:
            step.error = why
            self._steps.append(step)
            self.logger("navigator", {"action": action, "refused": why})
            return state_before, f"refused: {why}"

        point = self._resolve_tap_point(signal, width, height)
        assert point is not None
        # The matched box lives in FRAME space. If the frame is not the display
        # grid (a 1600x720 stream for a 1612x720 screen), the raw centre is a
        # few pixels off, and a control near an edge can miss entirely. Map it or
        # refuse — never tap a frame-space coordinate on the real display.
        mapped = self._map_tap_point(point, frame_size=(width, height), meta=meta)
        if mapped is None:
            step.error = "coordinate transform unproven; tap refused"
            self._steps.append(step)
            self.logger("navigator", {"action": action,
                                      "refused": step.error})
            return state_before, f"refused: {step.error}"
        step.point = mapped.as_tuple()
        if self.dry_run:
            step.error = "dry run: no input sent"
            self._steps.append(step)
            return state_before, "dry run: no input sent"

        # Journal the irreversible navigation gestures BEFORE the tap. `TAP_MULAI` buys
        # a round and `CONFIRM_ROUND_END` closes one; both are exactly the class the
        # journal exists for, and both are issued from here rather than ActionExecutor.
        # Written for the irreversible action types only, so ordinary navigation taps do
        # not pay a write per step.
        journal_id = ""
        if self.journal is not None and not self.dry_run:
            from .action_journal import IRREVERSIBLE
            if action in IRREVERSIBLE:
                self._journal_seq += 1
                journal_id = f"nav:{action}#{self._journal_seq}"
                self.journal.note_intent(journal_id, action,
                                         point=mapped.as_tuple(),
                                         gesture_kind="tap",
                                         state_before=state_before,
                                         confidence=round(signal.confidence, 3))

        self.controller.tap(mapped.x, mapped.y)
        step.tapped = True
        self.logger("navigator", {"action": action, "tap": mapped.as_tuple(),
                                  "frame_point": point.as_tuple(),
                                  "confidence": round(signal.confidence, 3)})

        after_state, after_img, after_png, _ = self._wait_for_state(
            wanted, self.clock() + (timeout or self.transition_timeout))
        step.state_after = after_state
        # Compare the IMAGES, not the PNG bytes. A streaming provider returns
        # `png=b""` with the pixels in `bgr`, so `diff_score(png, after_png)`
        # raised `!buf.empty()` from cv2.imdecode — and it did so *after* the tap
        # had already been sent, crashing the run mid-transition. Pass arrays;
        # `diff_score` accepts both.
        before_img = img
        if after_img is not None and before_img is not None:
            step.diff = diff_score(before_img, after_img)
            step.changed = step.diff >= self.change_threshold
        if after_png is not None or after_img is not None:
            step.after_shot = self._save(after_png if after_png else after_img,
                                         f"{after_state.lower()}_{action}")
        self._steps.append(step)

        # Close the journal entry with what the screen actually did. `dispatched` means
        # the tap was sent (not that the game accepted it); `verified` is the transition
        # check. Without this an intent from a ticketed tap would stay unresolved forever
        # and the preflight would block every later run.
        if journal_id and self.journal is not None:
            self.journal.note_dispatched(journal_id, action, ok=True,
                                         gesture="tap",
                                         changed=bool(step.changed),
                                         diff=round(step.diff, 2))
            self.journal.note_verified(journal_id, action, verified=after_state in wanted,
                                       reason=f"state {state_before} -> {after_state}",
                                       changed=bool(step.changed))

        if after_state in wanted:
            return after_state, f"reached {after_state}"
        if after_state == "STOPPED":
            return after_state, "emergency stop during transition"
        return after_state, (f"transition not confirmed after {timeout or self.transition_timeout:.0f}s "
                             f"(screen stayed {after_state})")

    def _dry_run_report(self, result: NavResult, signal: Signal, state: str,
                        action: str, reason: str, img, png: bytes) -> NavResult:
        """Record what a live run *would* do, then stop. Never sends input."""
        height, width = img.shape[:2]
        point = self._resolve_tap_point(signal, width, height)
        step = Step(index=len(self._steps) + 1, state_before=state, state_after=state,
                    action=action, reason=reason, confidence=signal.confidence,
                    point=point.as_tuple() if point else None,
                    timestamp=time.time())
        step.signals = {k: v.confidence for k, v in self.observe(img)[1].items()}
        step.before_shot = self._save(png, f"{state.lower()}_{action}")
        step.error = "dry run: no input sent"
        self._steps.append(step)
        result.status = "dry_run"
        result.final_state = state
        result.detail = (f"dry run: at {state}, would {action} at "
                         f"{step.point} (confidence {signal.confidence:.3f})")
        return self._finish(result)

    # ------------------------------------------------------------------- run
    def _finish(self, result: NavResult) -> NavResult:
        """Attach the decision log. Evidence must reach the report, not just self."""
        result.steps = list(self._steps)
        return result

    def run(self, max_steps: int | None = None) -> NavResult:
        """Drive to UNDERSEA_RESTAURANT / ENTRY_SCREEN and stop before the ticket tap."""
        budget = max_steps or self.max_steps
        popup_closes = 0
        lobby_settled = False
        tapped_event_arrow = False
        tapped_event_tab = False
        result = NavResult(status="failed", final_state="UNKNOWN")

        for _ in range(budget):
            if self._stop:
                result.status, result.detail = "stopped", "emergency stop"
                return self._finish(result)

            # APP_CLOSED is decided from the window manager, not from pixels.
            if not self._app_foreground():
                result.final_state = APP_CLOSED
                step = Step(index=len(self._steps) + 1, state_before=APP_CLOSED,
                            state_after=APP_LAUNCHING, action="LAUNCH_APP",
                            reason="MLBB not in the foreground", timestamp=time.time())
                if self.dry_run:
                    step.error = "dry run: no launch sent"
                    self._steps.append(step)
                    result.status, result.detail = "entry_ready", "dry run: would launch MLBB"
                    result.final_state = APP_CLOSED
                    return self._finish(result)
                self.launcher()
                step.tapped = True
                self._steps.append(step)
                state, img, png, post_signals = self._wait_for_state(
                    {LOBBY, EVENT_MENU, UNDERSEA_RESTAURANT, "POPUP", INVITE_POPUP},
                    self.clock() + self.launch_timeout)
                # Record what the launch actually produced, not just that a
                # command was sent: the step log is the run's only evidence.
                step.state_after = state
                step.changed = state in {LOBBY, EVENT_MENU, UNDERSEA_RESTAURANT, "POPUP", INVITE_POPUP}
                step.signals = {k: v.confidence for k, v in post_signals.items()}
                if png is not None:
                    step.after_shot = self._save(png, f"{state.lower()}_launch")
                if state == "STOPPED":
                    result.status, result.detail = "stopped", "emergency stop while launching"
                    return self._finish(result)
                if state == "UNKNOWN":
                    result.status = "failed"
                    result.final_state = APP_LAUNCHING
                    result.detail = ("MLBB launched but no known screen appeared within "
                                     f"{self.launch_timeout:.0f}s")
                    return self._finish(result)
                continue

            frame = self.capture.capture()
            img = frame_image(frame)
            state, signals = self.observe(img)

            if state == GAMEPLAY_CONFIRMED:
                result.final_state = GAMEPLAY_CONFIRMED
                result.status, result.reached = "reached", True
                result.gameplay_proven = True
                result.detail = "session clock badge detected: inside the minigame"
                return self._finish(result)

            if state == INVITE_POPUP:
                popup_closes += 1
                if popup_closes > self.max_popup_closes:
                    result.final_state = INVITE_POPUP
                    result.status = "unknown_screen"
                    result.detail = (f"still behind a modal after {self.max_popup_closes} "
                                     "close/decline attempts; stopping instead of tapping blindly")
                    return self._finish(result)
                decline_sig = signals["nav:invite_decline"]
                if self.dry_run:
                    return self._dry_run_report(
                        result, decline_sig, INVITE_POPUP, "DECLINE_INVITE",
                        "friend invite modal blocks the screen; decline via Tolak",
                        img, frame.png)
                new_state, note = self._tap_and_verify(
                    decline_sig, INVITE_POPUP, "DECLINE_INVITE",
                    "friend invite modal blocks the screen; decline via Tolak",
                    img, frame.png,
                    {LOBBY, EVENT_MENU, UNDERSEA_RESTAURANT, "POPUP", GAMEPLAY_CONFIRMED, ROUND_END},
                    meta=getattr(frame, "meta", None))
                result.final_state = new_state
                if note.startswith("refused") or new_state in {"STOPPED", "UNKNOWN"}:
                    result.status = "unknown_screen" if new_state == "UNKNOWN" else "failed"
                    result.detail = note
                    return self._finish(result)
                if new_state == UNDERSEA_RESTAURANT and not self.allow_ticket_spend:
                    result.status = "entry_ready"
                    result.detail = "Undersea Restaurant entry page reached after declining invite"
                    return self._finish(result)
                continue

            if state == "POPUP":
                popup_closes += 1
                if popup_closes > self.max_popup_closes:
                    result.final_state = "POPUP"
                    result.status = "unknown_screen"
                    result.detail = (f"still behind an event popup after {self.max_popup_closes} "
                                     "close attempts; stopping instead of tapping blindly")
                    return self._finish(result)
                # Tap whichever close art actually matched this overlay.
                close_signal = max((signals["nav:popup_close"],
                                    signals["nav:popup_close_promo"]),
                                   key=lambda s: s.confidence)
                if self.dry_run:
                    return self._dry_run_report(
                        result, close_signal, "POPUP", "CLOSE_POPUP",
                        "event popup covers the lobby; its measured X is the only safe target",
                        img, frame.png)
                new_state, note = self._tap_and_verify(
                    close_signal, "POPUP", "CLOSE_POPUP",
                    "event popup covers the lobby; its measured X is the only safe target",
                    img, frame.png,
                    {LOBBY, EVENT_MENU, UNDERSEA_RESTAURANT, "POPUP", INVITE_POPUP, GAMEPLAY_CONFIRMED},
                    meta=getattr(frame, "meta", None))
                result.final_state = new_state
                if note.startswith("refused") or new_state == "STOPPED":
                    result.status, result.detail = "failed", note
                    return self._finish(result)
                continue

            if state == ROUND_END:
                confirm_sig = signals["nav:round_confirm"]
                if self.dry_run:
                    return self._dry_run_report(
                        result, confirm_sig, ROUND_END, "CONFIRM_ROUND_END",
                        "round-end Tagihan clipboard matched; confirm to return to entry page",
                        img, frame.png)
                new_state, note = self._tap_and_verify(
                    confirm_sig, ROUND_END, "CONFIRM_ROUND_END",
                    "round-end Tagihan clipboard matched; confirm to return to entry page",
                    img, frame.png,
                    {UNDERSEA_RESTAURANT, EVENT_MENU, LOBBY, INVITE_POPUP, "POPUP"},
                    meta=getattr(frame, "meta", None))
                result.final_state = new_state
                if note.startswith("refused") or new_state in {"STOPPED", "UNKNOWN"}:
                    result.status = "unknown_screen" if new_state == "UNKNOWN" else "failed"
                    result.detail = note
                    return self._finish(result)
                if new_state == UNDERSEA_RESTAURANT and not self.allow_ticket_spend:
                    result.status = "entry_ready"
                    result.detail = "Undersea Restaurant entry page reached after round summary"
                    return self._finish(result)
                continue

            if state == EVENT_MENU:
                if signals["nav:event_resto"].passed and not tapped_event_arrow:
                    sig = signals["nav:event_resto"]
                    action = "OPEN_UNDERSEA"
                    reason = "event hub 'Restoran Bawah Laut' card arrow matched"
                    tapped_event_arrow = True
                elif signals["nav:event_resto_tab"].passed and not tapped_event_tab:
                    sig = signals["nav:event_resto_tab"]
                    action = "OPEN_UNDERSEA_TAB"
                    reason = "event hub left-sidebar 'Restoran Bawah Laut' tab matched"
                    tapped_event_tab = True
                else:
                    result.final_state = EVENT_MENU
                    result.status = "failed"
                    result.detail = ("no untried Event Hub target left on EVENT_MENU")
                    return self._finish(result)

                if self.dry_run:
                    return self._dry_run_report(
                        result, sig, EVENT_MENU, action, reason, img, frame.png)
                new_state, note = self._tap_and_verify(
                    sig, EVENT_MENU, action, reason, img, frame.png,
                    {UNDERSEA_RESTAURANT, ENTRY_SCREEN, INVITE_POPUP, "POPUP", GAMEPLAY_CONFIRMED},
                    meta=getattr(frame, "meta", None))
                result.final_state = new_state
                if new_state == EVENT_MENU:
                    if ((not signals["nav:event_resto"].passed or tapped_event_arrow)
                            and (not signals["nav:event_resto_tab"].passed or tapped_event_tab)):
                        result.status = "failed"
                        result.detail = ("Event Hub tap left screen on EVENT_MENU with no untried fallback")
                        return self._finish(result)
                    continue
                if new_state == UNDERSEA_RESTAURANT and not self.allow_ticket_spend:
                    result.status = "entry_ready"
                    result.detail = "Undersea Restaurant entry page reached"
                    return self._finish(result)
                if note.startswith("refused") or new_state in {"STOPPED", "UNKNOWN"}:
                    result.status = "unknown_screen" if new_state == "UNKNOWN" else "failed"
                    result.detail = note
                    return self._finish(result)
                continue

            if state == LOBBY:
                if not self.dry_run and not lobby_settled and self.lobby_settle > 0:
                    self.logger("navigator", {"event": "lobby_settle", "seconds": self.lobby_settle})
                    self.sleep(self.lobby_settle)
                    lobby_settled = True
                    continue
                if self.dry_run:
                    return self._dry_run_report(
                        result, signals["nav:event"], LOBBY, "OPEN_EVENT",
                        "main-lobby left rail Event button matched", img, frame.png)
                new_state, note = self._tap_and_verify(
                    signals["nav:event"], LOBBY, "OPEN_EVENT",
                    "main-lobby left rail Event button matched",
                    img, frame.png,
                    # Never wait for "UNKNOWN": the frame right after the tap is
                    # a transition frame (loading fade, partially drawn page).
                    # Accepting it ended the wait early and reported a reached
                    # page as unknown_screen.
                    {EVENT_MENU, UNDERSEA_RESTAURANT, "POPUP", INVITE_POPUP, GAMEPLAY_CONFIRMED},
                    meta=getattr(frame, "meta", None))
                result.final_state = new_state
                if new_state == UNDERSEA_RESTAURANT and not self.allow_ticket_spend:
                    result.status = "entry_ready"
                    result.detail = "Undersea Restaurant entry page reached"
                    return self._finish(result)
                if new_state in {EVENT_MENU, UNDERSEA_RESTAURANT}:
                    # The hub (or entry page when allow_ticket_spend=True) is
                    # handled on the next loop iteration.
                    continue
                if note.startswith("refused") or new_state in {"STOPPED", "UNKNOWN"}:
                    result.status = "unknown_screen" if new_state == "UNKNOWN" else "failed"
                    result.detail = note
                    return self._finish(result)
                continue

            if state == UNDERSEA_RESTAURANT:
                result.final_state = UNDERSEA_RESTAURANT
                result.status = "entry_ready"
                result.detail = ("Undersea Restaurant entry page reached; the Mulai tap "
                                 "costs a ticket and needs its own confirmation")
                if self.allow_ticket_spend:
                    if self.dry_run:
                        return self._dry_run_report(
                            result, signals["button:mulai"], UNDERSEA_RESTAURANT, "TAP_MULAI",
                            "ticket spend authorised, but dry_run is active", img, frame.png)
                    if self.ticket_reader is not None:
                        try:
                            reading = self.ticket_reader()
                        except Exception as exc:  # noqa: BLE001 - fail closed before spending ticket
                            result.status = "failed"
                            result.detail = f"ticket precheck failed before Mulai: {exc}"
                            return self._finish(result)
                        if reading is None or not reading.known or reading.count is None:
                            result.status = "failed"
                            result.detail = "ticket balance unknown; Mulai tap refused"
                            return self._finish(result)
                        if reading.count <= 0:
                            result.status = "no_tickets"
                            result.detail = "ticket balance is 0; Mulai tap refused"
                            return self._finish(result)
                    # Undersea must NOT be a wanted target: the page stays drawn
                    # while the session loads, so accepting it reports "reached
                    # UNDERSEA_RESTAURANT" the instant the tap lands and hides
                    # whether the ticket actually bought a session.
                    new_state, note = self._tap_and_verify(
                        signals["button:mulai"], UNDERSEA_RESTAURANT, "TAP_MULAI",
                        "ticket spend explicitly authorised by the caller",
                        img, frame.png, {GAMEPLAY_CONFIRMED, ENTRY_SCREEN, INVITE_POPUP},
                        meta=getattr(frame, "meta", None))
                    result.final_state = new_state
                    if new_state == INVITE_POPUP:
                        continue
                    if new_state == GAMEPLAY_CONFIRMED:
                        result.status, result.reached = "reached", True
                        result.gameplay_proven = True
                        result.ticket_spent = True
                        result.detail = "in-game session confirmed by the clock badge"
                    elif new_state == ENTRY_SCREEN:
                        result.status = "entry_ready"
                        result.ticket_spent = True
                        result.detail = "Mulai accepted; loading the session"
                    else:
                        result.status, result.detail = "failed", note
                return self._finish(result)

            # Unrecognised frame: stop and report. Never spam taps.
            result.final_state = "UNKNOWN"
            result.status = "unknown_screen"
            near = ", ".join(f"{k}={v.confidence:.2f}" for k, v in signals.items()
                             if v.confidence >= 0.6)
            result.detail = ("no known screen matched; top scores: " +
                             ", ".join(f"{k}={v.confidence:.2f}" for k, v in signals.items()) +
                             (f" (near misses: {near})" if near else ""))
            if self.visual_advisor is not None:
                try:
                    diag = self.visual_advisor.diagnose_screen(
                        frame.png, {k: round(float(v.confidence), 3) for k, v in signals.items()})
                    result.jev_diagnosis = diag.as_dict() if hasattr(diag, "as_dict") else dict(diag)
                except Exception as exc:  # noqa: BLE001 - diagnostic failure must never hide unknown_screen
                    result.jev_diagnosis = {"error": str(exc)}
            return self._finish(result)

        # Budget exhausted: report the last screen actually observed, so a run
        # that reached the entry page but ran out of steps does not claim to be
        # back at APP_CLOSED.
        last = self._steps[-1].state_after if self._steps else result.final_state
        result.final_state = last
        if last == UNDERSEA_RESTAURANT:
            result.status = "entry_ready"
            result.detail = ("Undersea Restaurant entry page reached, but the step "
                             f"budget ({budget}) ended the run before it returned")
        else:
            result.status = "failed"
            result.detail = (f"step budget exhausted ({budget}); last screen was {last}")
        return self._finish(result)


def build_navigator(config, controller, capture, engine, logger=None,
                    dry_run: bool = True, visual_advisor=None,
                    ticket_reader=None, journal=None) -> GameNavigator:
    """Wire a GameNavigator from a Config object (no game coordinates here)."""
    cfg = config.section("navigator") if hasattr(config, "section") else (config or {})
    cfg = dict(cfg)
    cfg["dry_run"] = dry_run
    shot_dir = cfg.get("shot_dir") or "logs/capture/navigator"
    try:
        shot_dir = str(config.resolve_path(shot_dir)) if hasattr(config, "resolve_path") else shot_dir
    except Exception:
        pass
    forbidden: list[Box] = []
    profile_raw = config.get("vision.profile_path") if hasattr(config, "get") else None
    if profile_raw:
        try:
            profile_path = (config.resolve_path(profile_raw)
                            if hasattr(config, "resolve_path") else Path(profile_raw))
            if Path(profile_path).exists():
                from .layout_profile import LayoutProfile

                forbidden = list(LayoutProfile.load(profile_path).forbidden)
        except Exception as exc:  # noqa: BLE001
            if logger is not None:
                _as_log_fn(logger)("navigator", {"profile_load_warning": str(exc)})
    return GameNavigator(controller, capture, engine, config=cfg, logger=logger,
                         shot_dir=shot_dir, forbidden=forbidden,
                         visual_advisor=visual_advisor, ticket_reader=ticket_reader,
                         journal=journal)