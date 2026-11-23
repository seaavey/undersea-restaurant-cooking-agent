"""Entry gate: detect and safely tap the calibrated minigame entry button."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from .screen_capture import diff_score
from .types import Box, Detection, Point


@dataclass
class GateResult:
    status: str  # entry_confirmed | no_entry_visible | entry_failed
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
                 logger=None, ticket_reader=None, journal=None):
        cfg = config or {}
        self.engine = engine
        self.controller = controller
        self.capture = capture
        self.logger = logger or (lambda *a, **k: None)
        self.templates = list(cfg.get("entry_templates") or ["entry:mulai", "button:mulai"])
        self.threshold = float(cfg.get("entry_threshold", 0.85))
        self.safe_region = Box.from_any(cfg["entry_safe_region"]) if cfg.get("entry_safe_region") else None
        self.calibration_size = tuple(cfg.get("entry_calibration_size", (0, 0)))
        self.post_tap_wait = float(cfg.get("entry_post_tap_wait", 2.5))
        self.change_threshold = float(cfg.get("frame_diff_threshold", 2.0))
        self.max_attempts = int(cfg.get("entry_max_attempts", 2))
        self.forbidden_check = cfg.get("forbidden_check")
        self.ticket_reader = ticket_reader
        self.journal = journal
        self.pending_action = None

    def confirm_gameplay(self) -> None:
        if self.pending_action is not None:
            self.journal.note_verified(self.pending_action, "TAP_MULAI", True,
                                       reason="positive gameplay observation")
            self.pending_action = None

    def find_entry(self, img) -> tuple[Detection, Box, tuple[int, int]] | None:
        best: tuple[Detection, Box, tuple[int, int]] | None = None
        for name in self.templates:
            template = self.engine.library.templates.get(name)
            if template is None or not hasattr(template.path, "with_suffix"):
                continue
            meta = {}
            meta_path = template.path.with_suffix(".json")
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            safe_region = self.safe_region or meta.get("source_box")
            if self.safe_region is not None:
                calibration_size = self.calibration_size
            else:
                calibration_size = tuple(meta.get("calibration_size", (0, 0)))
            if safe_region is None or len(calibration_size) != 2 or min(calibration_size) <= 0:
                continue
            try:
                region = Box.from_any(safe_region)
            except (TypeError, ValueError, KeyError):
                continue
            size = (int(calibration_size[0]), int(calibration_size[1]))
            for hit in self.engine.detect(img, name):
                if hit.box is None or hit.confidence < self.threshold:
                    continue
                if best is None or hit.confidence > best[0].confidence:
                    best = (hit, region, size)
        return best

    def _scale_region(self, region: Box, width: int, height: int,
                      calibration_size: tuple[int, int]) -> Box:
        calibration_width, calibration_height = calibration_size
        if calibration_width <= 0 or calibration_height <= 0:
            return Box(0, 0, 0, 0)
        return Box(int(region.x * width / calibration_width),
                   int(region.y * height / calibration_height),
                   int(region.w * width / calibration_width),
                   int(region.h * height / calibration_height)).clip(width, height)

    def enter(self, dry_run: bool = False) -> GateResult:
        from .screen_capture import frame_image as _px

        frame = self.capture.capture()
        img = _px(frame)
        found = self.find_entry(img)
        if found is None:
            return GateResult(status="no_entry_visible",
                              detail="no entry template matched above threshold")
        hit, safe_region, calibration_size = found
        if hit.box is None:
            return GateResult(status="entry_failed", detail="entry detection has no bounding box")
        point = hit.point or hit.box.center
        result = GateResult(status="entry_failed", confidence=hit.confidence, point=point)
        width, height = frame.width, frame.height
        if width <= 0 or height <= 0:
            result.detail = "invalid frame dimensions; entry tap refused"
            return result
        region = self._scale_region(safe_region, width, height, calibration_size)
        if not (0 <= point.x < width and 0 <= point.y < height):
            result.detail = "entry tap point outside screen; tap refused"
            return result
        if region.is_empty() or not (region.x <= point.x < region.x2 and
                                     region.y <= point.y < region.y2):
            result.detail = "entry tap point outside calibrated button region; tap refused"
            return result
        if self.forbidden_check and self.forbidden_check(point.x, point.y, width, height):
            result.detail = "entry button inside forbidden region; tap refused"
            return result
        if dry_run:
            return GateResult(status="entry_confirmed", tapped=False, point=point,
                              confidence=hit.confidence, detail="dry run: no input sent")
        if self.ticket_reader is None:
            result.detail = "ticket precheck unavailable; entry tap refused"
            return result
        try:
            ticket = self.ticket_reader()
        except Exception as exc:  # noqa: BLE001 - fail closed before entry tap
            result.detail = f"ticket precheck failed; entry tap refused: {exc}"
            return result
        if ticket is None or not ticket.known or ticket.count is None or ticket.count <= 0:
            result.detail = "ticket count unknown or zero; entry tap refused"
            return result
        # `count` is a balance, so it alone does not prove affordability: the
        # button price must also be known and covered by it.
        affordable = ticket.affordable
        if affordable is None:
            result.detail = "round cost unknown; entry tap refused"
            return result
        if not affordable:
            result.detail = (f"balance {ticket.count} below round cost "
                             f"{ticket.round_cost}; entry tap refused")
            return result

        if self.journal is not None:
            display = (getattr(frame, "meta", None) or {}).get("display_size")
            if display is not None:
                from .geometry import CoordinateError, FrameMapper

                try:
                    display_width, display_height = map(int, display)
                    mapper = FrameMapper(width, height, display_width, display_height)
                    point = mapper.map_point(point)
                except (TypeError, ValueError, CoordinateError):
                    result.detail = "coordinate transform unproven; entry tap refused"
                    return result
                if self.forbidden_check and self.forbidden_check(
                        point.x, point.y, display_width, display_height):
                    result.detail = "entry button inside forbidden display region; tap refused"
                    return result
                result.point = point

        for attempt in range(1, self.max_attempts + 1):
            result.attempts = attempt
            if self.journal is None:
                self.controller.tap(point.x, point.y)
            else:
                self.pending_action = self.journal.tap_irreversible(
                    "TAP_MULAI", self.controller.tap, point.x, point.y)
            result.tapped = True
            time.sleep(self.post_tap_wait)
            after = self.capture.capture()
            changed = diff_score(_px(frame), _px(after)) >= self.change_threshold
            still_there = self.find_entry(_px(after))
            result.history.append({
                "attempt": attempt,
                "changed": changed,
                "entry_still_visible": still_there is not None,
                "diff": round(diff_score(_px(frame), _px(after)), 2),
            })
            self.logger("entry_gate", {"attempt": attempt, "changed": changed,
                                       "still_visible": still_there is not None})
            if changed and still_there is None:
                result.status = "entry_confirmed"
                result.detail = "screen changed and entry button disappeared"
                return result
            if self.pending_action or still_there is None:
                break
            if still_there[0].box is None:
                result.detail = "entry detection lost bounding box; stopped retrying"
                break
            frame = after
            hit, safe_region, calibration_size = still_there
            point = hit.point or hit.box.center
            region = self._scale_region(safe_region, frame.width, frame.height, calibration_size)
            if not (0 <= point.x < frame.width and 0 <= point.y < frame.height) or \
                    region.is_empty() or not (region.x <= point.x < region.x2 and
                                              region.y <= point.y < region.y2):
                result.detail = "entry retry target left the calibrated button region; stopped"
                break
        result.detail = "entry transition not confirmed"
        return result
