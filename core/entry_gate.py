"""Entry gate: get from the event lobby into the minigame, verified.

The lobby is recognised by harvested templates prefixed `entry:` (e.g.
`entry:mulai` captured from the real "Mulai" button). Behaviour:

    1. look for an `entry:*` template (or `button:mulai`);
    2. if found, tap it and wait until the screen actually changes;
    3. re-check: once the entry button is gone, the session has started.

Nothing here knows *where* the button is on a new resolution: positions come
from template matching on the live screenshot. If the button is not visible
the gate reports `no_entry_visible` and the caller decides (wait / abort)
instead of tapping blindly.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .screen_capture import diff_score
from .types import Box, Detection, Point


@dataclass
class GateResult:
    status: str                      # entered | already_inside | no_entry_visible | tap_failed | timeout
    tapped: bool = False
    point: Point | None = None
    confidence: float = 0.0
    attempts: int = 0
    detail: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "tapped": self.tapped,
            "point": self.point.as_tuple() if self.point else None,
            "confidence": round(float(self.confidence), 3),
            "attempts": self.attempts,
            "detail": self.detail,
            "history": self.history,
        }


class EntryGate:
    def __init__(self, engine, controller, capture, config: dict[str, Any] | None = None,
                 logger=None, ticket_reader=None):
        cfg = config or {}
        self.engine = engine
        self.controller = controller
        self.capture = capture
        self.logger = logger or (lambda *a, **k: None)
        self.templates = list(cfg.get("entry_templates") or ["entry:mulai", "button:mulai"])
        self.threshold = float(cfg.get("entry_threshold", 0.85))
        self.post_tap_wait = float(cfg.get("entry_post_tap_wait", 2.5))
        self.change_threshold = float(cfg.get("frame_diff_threshold", 2.0))
        self.max_attempts = int(cfg.get("entry_max_attempts", 2))
        self.forbidden_check = cfg.get("forbidden_check")  # callable(x, y, w, h) -> bool
        self.ticket_reader = ticket_reader

    # ------------------------------------------------------------------ find
    def find_entry(self, img) -> Detection | None:
        best: Detection | None = None
        for name in self.templates:
            for hit in self.engine.detect(img, name):
                if hit.box is None:
                    continue
                if hit.confidence >= self.threshold and (best is None or hit.confidence > best.confidence):
                    best = hit
        return best

    # ------------------------------------------------------------------- run
    def enter(self, dry_run: bool = False) -> GateResult:
        from .screen_capture import decode_png

        frame = self.capture.capture()
        img = decode_png(frame.png)
        hit = self.find_entry(img)
        if hit is None:
            return GateResult(status="no_entry_visible",
                              detail="no entry template matched above threshold")

        result = GateResult(status="tap_failed", confidence=hit.confidence,
                            point=hit.point or hit.box.center)
        for attempt in range(1, self.max_attempts + 1):
            result.attempts = attempt
            point = hit.point or hit.box.center
            w, h = frame.width, frame.height
            if self.forbidden_check and self.forbidden_check(point.x, point.y, w, h):
                result.detail = "entry button inside forbidden region"
                return result
            if dry_run:
                result.status = "entered"
                result.tapped = False
                result.detail = "dry run: would tap entry button"
                return result
            if self.ticket_reader is None:
                result.status = "tap_failed"
                result.detail = "ticket precheck unavailable; entry tap refused"
                return result
            try:
                ticket = self.ticket_reader()
            except Exception as exc:  # noqa: BLE001 - fail closed before entry tap
                result.status = "tap_failed"
                result.detail = f"ticket precheck failed; entry tap refused: {exc}"
                return result
            if ticket is None or not ticket.known or ticket.count is None or ticket.count <= 0:
                result.status = "tap_failed"
                result.detail = "ticket count unknown or zero; entry tap refused"
                return result
            self.controller.tap(point.x, point.y)
            result.tapped = True
            time.sleep(self.post_tap_wait)
            after = self.capture.capture()
            changed = diff_score(frame.png, after.png) >= self.change_threshold
            still_there = self.find_entry(decode_png(after.png))
            result.history.append({
                "attempt": attempt,
                "changed": changed,
                "entry_still_visible": bool(still_there),
                "diff": round(diff_score(frame.png, after.png), 2),
            })
            self.logger("entry_gate", {"attempt": attempt, "changed": changed,
                                       "still_visible": bool(still_there)})
            if changed and still_there is None:
                result.status = "entered"
                result.detail = "screen changed and entry button disappeared"
                return result
            if changed and still_there is not None:
                result.detail = "screen changed but entry button still visible"
            elif not changed:
                result.detail = "no visible change after tap"
            frame = after
            img = decode_png(frame.png)
            hit = still_there
            if hit is None:
                break
        if hit is None and result.history and result.history[-1]["changed"]:
            result.status = "entered"
        elif hit is None:
            result.status = "timeout"
        return result
