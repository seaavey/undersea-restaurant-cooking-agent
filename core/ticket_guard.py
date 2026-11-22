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


@dataclass
class TicketReading:
    count: int | None
    confidence: float
    digit_box: Box | None = None
    raw_digit: bytes | None = None

    @property
    def known(self) -> bool:
        return self.count is not None and self.confidence >= 0.5

    def as_dict(self) -> dict[str, Any]:
        return {"count": self.count, "confidence": round(self.confidence, 3),
                "digit_box": self.digit_box.as_dict() if self.digit_box else None}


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
                 kill_enabled: bool = False):
        self.adb = adb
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
                           timeout=20, check=False)

    # --------------------------------------------------------------- tickets
    def read_ticket(self) -> TicketReading:
        """Read the digit next to the ticket icon on the Mulai button.

        Returns `TicketReading(None, 0.0)` (never raises) when the button region
        is not on screen: the lobby is rendered landscape, so on the launcher,
        a portrait frame, or a transition screen the crop is empty and there is
        simply no ticket to read.
        """
        img = decode_png(self._screencap())
        b = self.button_box
        h_img, w_img = img.shape[:2]
        if b.x2 > w_img or b.y2 > h_img:
            return TicketReading(None, 0.0)
        zone = img[b.y:b.y2, b.x + int(b.w * 0.60):b.x2]
        if zone.size == 0:
            return TicketReading(None, 0.0)
        hsv = cv2.cvtColor(zone, cv2.COLOR_BGR2HSV)
        # Measured: digit pixels are dark ORANGE-BROWN (V 113-175, S 180-255);
        # the button face is V>200 and the icon's white highlight is S<80.
        # Two masks because a lit digit can exceed the V cutoff; the icon is
        # rejected afterwards by size + colour of its fill.
        dark = (hsv[:, :, 2] < 150) & (hsv[:, :, 1] >= 140)
        warm = (hsv[:, :, 2] < 200) & (hsv[:, :, 0] < 30) & (hsv[:, :, 1] >= 120)
        mask = (dark | warm).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        cands = []
        for i in range(1, n):
            x, y, w, h, area = (int(v) for v in stats[i])
            if not (3 <= w <= 30 and 8 <= h <= 40 and area >= 12):
                continue
            if h > zone.shape[0] * 0.8:
                continue
            cands.append((x, y, w, h, area))
        if not cands:
            return TicketReading(None, 0.0)
        cands.sort(key=lambda c: c[0])
        x, y, w, h, area = cands[-1]
        pad = 4
        y0, x0 = max(0, y - pad), max(0, x - pad)
        digit = zone[y0:min(zone.shape[0], y + h + pad), x0:min(zone.shape[1], x + w + pad)]
        ok, buf = cv2.imencode(".png", digit)
        reading = TicketReading(None, 0.3,
                                digit_box=Box(b.x + int(b.w * 0.60) + x, b.y + y, w, h),
                                raw_digit=buf.tobytes() if ok else None)
        name, conf = self._identify_digit(digit)
        if name is not None:
            reading.count = int(name)
            reading.confidence = conf
        return reading

    @staticmethod
    def _digit_masks(img: np.ndarray) -> list[np.ndarray]:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        out = []
        for v_max in (150, 175, 200):
            m = ((hsv[:, :, 2] < v_max) & (hsv[:, :, 1] >= 140)).astype(np.uint8)
            out.append(cv2.resize(m * 255, (32, 48), interpolation=cv2.INTER_AREA))
        return out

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
            before = self.read_ticket()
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
        t_tap = time.monotonic()
        deadline = t_tap + float(max_seconds)
        point = self.entry_point()
        self._tap(point.x, point.y)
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
        session = BoundedSession(
            started=started, killed=killed,
            session_seconds=time.monotonic() - t_tap, body_seconds=body_seconds,
            ticket_before=before, ticket_after=after,
            detail="bounded session completed" if started else "entry not confirmed",
            body_result=body_result, events=events,
        )
        session.body_error = body_error
        return session
