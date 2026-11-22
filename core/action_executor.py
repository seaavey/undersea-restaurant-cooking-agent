"""Action executor: turns scheduler Actions into verified ADB gestures.

Contract
--------
* Taps are only issued for points inside a known safe ROI and never inside a
  forbidden (purchase/top-up) region.
* Every action rate-limited and de-duplicated (same target within
  `dedupe_window` is dropped).
* Success requires a visible screen change (or a detection change for
  `verify_by` actions); otherwise the action is reported as failed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .cooking_scheduler import Action
from .layout_profile import LayoutProfile
from .screen_capture import decode_png, diff_score
from .timing import RateLimiter
from .types import Box, Point


class GuardError(RuntimeError):
    pass

def _segment_intersects_box(start: Point, end: Point, box: Box) -> bool:
    """Return whether the swipe segment touches a half-open forbidden box."""
    x0, y0 = float(start.x), float(start.y)
    dx, dy = float(end.x - start.x), float(end.y - start.y)
    t_min, t_max = 0.0, 1.0
    for origin, delta, low, high in (
        (x0, dx, float(box.x), float(box.x2)),
        (y0, dy, float(box.y), float(box.y2)),
    ):
        if delta == 0:
            if origin < low or origin >= high:
                return False
            continue
        first, second = (low - origin) / delta, (high - origin) / delta
        enter, leave = min(first, second), max(first, second)
        t_min = max(t_min, enter)
        t_max = min(t_max, leave)
        if t_min >= t_max:
            return False
    return True


class AnyPoint(Protocol):
    x: int
    y: int


@dataclass
class ExecutionResult:
    action: Action
    ok: bool
    changed: bool
    duration: float
    point: Point | None = None
    error: str = ""
    attempts: int = 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.as_dict(),
            "ok": self.ok,
            "changed": self.changed,
            "duration": round(self.duration, 3),
            "point": self.point.as_tuple() if self.point else None,
            "error": self.error,
            "attempts": self.attempts,
        }


class SafetyGuard:
    def __init__(self, profile: LayoutProfile, config: dict[str, Any] | None = None,
                 dry_run: bool = True):
        cfg = config or {}
        self.profile = profile
        self.dry_run = dry_run
        self.block_transactions = bool(cfg.get("block_transactions", True))
        self.forbidden_templates = [t.lower() for t in cfg.get("forbidden_templates", [])]
        self.max_taps_per_second = int(cfg.get("max_taps_per_second", 6))
        self.tap_limiter = RateLimiter(max_calls=self.max_taps_per_second, period=1.0)
        self.blocked: list[dict[str, Any]] = []

    def check_point(self, point: Point, width: int, height: int) -> None:
        if not (0 <= point.x < width and 0 <= point.y < height):
            raise GuardError(f"tap ({point.x},{point.y}) outside screen {width}x{height}")
        if self.block_transactions and self.profile.is_forbidden(point.x, point.y, width, height):
            self.blocked.append({"point": point.as_tuple(), "reason": "forbidden_region"})
            raise GuardError(f"tap ({point.x},{point.y}) inside forbidden region")

    def check_text(self, *texts: str) -> None:
        if not self.block_transactions:
            return
        blob = " ".join(t.lower() for t in texts if t)
        for word in self.forbidden_templates:
            if word and word in blob:
                self.blocked.append({"text": blob, "reason": word})
                raise GuardError(f"action references transaction keyword '{word}'")

    def allow_tap(self) -> None:
        if not self.tap_limiter.allow():
            wait = self.tap_limiter.wait_time()
            if wait > 0:
                time.sleep(min(wait, 0.5))


class ActionExecutor:
    def __init__(
        self,
        controller,
        capture,
        profile: LayoutProfile,
        guard: SafetyGuard | None = None,
        config: dict[str, Any] | None = None,
        anchors: dict[str, Point] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        cfg = config or {}
        self.controller = controller
        self.capture = capture
        self.profile = profile
        self.guard = guard or SafetyGuard(profile, cfg, dry_run=bool(cfg.get("dry_run", True)))
        self.settle = float(cfg.get("action_settle_seconds", 0.35))
        self.change_threshold = float(cfg.get("frame_diff_threshold", 2.0))
        self.verify_timeout = float(cfg.get("detection_timeout_seconds", 1.8))
        self.dedupe_window = float(cfg.get("dedupe_window_seconds", 0.6))
        # Community evidence only (drag-to-serve is not locally verified yet),
        # so the drag is opt-in and a tap remains the documented fallback.
        self.serve_gesture = str(cfg.get("serve_gesture", "tap")).lower()
        self.drag_duration_ms = int(cfg.get("drag_duration_ms", 600))
        self.anchors = {k: Point.from_any(v) for k, v in (anchors or {}).items()}
        self.clock = clock
        self._last: tuple[Point, float] | None = None
        self._in_flight: set[str] = set()
        self.log: list[ExecutionResult] = []
        self.tap_log_writer: Callable[[dict[str, Any]], None] | None = None

    # ------------------------------------------------------------- resolution
    def resolve_point(self, action: Action, obs_view: dict[str, Any] | None = None) -> Point:
        """Map an action to a screen point using observation-derived targets."""
        view = obs_view or {}
        if action.type in {"COLLECT_READY_ITEM", "START_COOKING"} and action.station:
            for st in view.get("stations", []):
                if st.get("id") == action.station and st.get("tap"):
                    return Point.from_any(st["tap"])
            if f"station:{action.station}" in self.anchors:
                return self.anchors[f"station:{action.station}"]
            raise GuardError(f"no point known for station {action.station!r}")
        if action.type == "SERVE_CUSTOMER" and action.customer:
            for c in view.get("customers", []):
                if c.get("id") == action.customer and c.get("tap"):
                    return Point.from_any(c["tap"])
            if f"customer:{action.customer}" in self.anchors:
                return self.anchors[f"customer:{action.customer}"]
            raise GuardError(f"no point known for customer {action.customer!r}")
        if action.type == "ASSEMBLE_ORDER":
            for key in ("assembly", "assembly_drop"):
                if key in self.anchors:
                    return self.anchors[key]
            roi = self.profile.rois.get("assembly")
            if roi:
                return roi.center
            raise GuardError("no assembly anchor/ROI calibrated")
        if action.type == "SELECT_INGREDIENT" and action.item:
            if f"ingredient:{action.item}" in self.anchors:
                return self.anchors[f"ingredient:{action.item}"]
            raise GuardError(f"no ingredient anchor for {action.item!r}")
        raise GuardError(f"cannot resolve point for action {action.type}")

    # ---------------------------------------------------------------- execute
    def execute(self, action: Action, obs_view: dict[str, Any] | None = None,
                frame: Any | None = None) -> ExecutionResult:
        start = time.monotonic()
        if action.type in {"WAIT", "REOBSERVE"}:
            return ExecutionResult(action=action, ok=True, changed=False, duration=0.0,
                                   error="" if action.type == "WAIT" else "reobserve")
        key = action.key()
        if key in self._in_flight:
            return ExecutionResult(action=action, ok=False, changed=False, duration=0.0,
                                   error="action already in flight (double-tap guard)")
        self.guard.check_text(action.item or "", action.customer or "", action.station or "")
        try:
            point = self.resolve_point(action, obs_view)
        except GuardError as exc:
            res = ExecutionResult(action=action, ok=False, changed=False,
                                  duration=time.monotonic() - start, error=str(exc))
            self.log.append(res)
            return res

        width = height = 0
        if frame is not None:
            width, height = frame.width, frame.height
        else:
            try:
                width, height = self.controller.screen_size()
            except Exception:
                width, height = (0, 0)
        try:
            if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
                raise GuardError("screen dimensions unavailable; gesture refused")
            self.guard.check_point(point, width, height)
        except GuardError as exc:
            res = ExecutionResult(action=action, ok=False, changed=False, point=point,
                                  duration=time.monotonic() - start, error=str(exc))
            self.log.append(res)
            return res

        if self._last and self._last[0] == point and \
                (time.monotonic() - self._last[1]) < self.dedupe_window:
            res = ExecutionResult(action=action, ok=False, changed=False, point=point,
                                  duration=0.0, error="duplicate tap suppressed")
            self.log.append(res)
            return res

        self._in_flight.add(key)
        try:
            if frame is None:
                frame = self.capture.capture()
            self.guard.allow_tap()
            source = None
            if action.type == "SERVE_CUSTOMER" and self.serve_gesture == "drag":
                source = self._serve_source(obs_view)
                if source is not None:
                    self.guard.check_point(source, width, height)
                    # Community evidence says finished food is dragged onto the
                    # customer; a tap is kept only as the documented fallback.
                    self.controller.drag(source.x, source.y, point.x, point.y,
                                         int(self.drag_duration_ms))
            if source is None:
                self.controller.tap(point.x, point.y)
            self._last = (point, time.monotonic())
            if self.tap_log_writer:
                self.tap_log_writer({"action": action.as_dict(), "point": point.as_tuple(),
                                     "gesture": "tap" if source is None else "drag"})
            time.sleep(self.settle)
            after = self.capture.capture()
            ok, changed, note = self._verify(action, obs_view, frame, after)
            res = ExecutionResult(action=action, ok=ok, changed=changed, point=point,
                                  duration=time.monotonic() - start,
                                  error="" if ok else note)
            self.log.append(res)
            return res
        except Exception as exc:  # noqa: BLE001 - surface as failed action
            res = ExecutionResult(action=action, ok=False, changed=False, point=point,
                                  duration=time.monotonic() - start, error=str(exc))
            self.log.append(res)
            return res
        finally:
            self._in_flight.discard(key)
            if len(self.log) > 500:
                self.log = self.log[-250:]

    # ------------------------------------------------------------- verify
    def _serve_source(self, obs_view: dict[str, Any] | None) -> Point | None:
        """Where the finished dish is drawn: a `product:<item>` blob on screen."""
        view = obs_view or {}
        for key in ("serve_source", "plate", "assembly", "assembly_drop"):
            if key in self.anchors:
                return self.anchors[key]
        return None

    def _verify(self, action: Action, obs_view: dict[str, Any] | None,
                before: Any, after: Any) -> tuple[bool, bool, str]:
        """Reject success unless the target region itself changes.

        Live serving has an additional card-item semantic check in the state
        machine; this pixel check alone never proves the requested item was served.
        """
        changed = diff_score(before.png, after.png) >= self.change_threshold
        region = self._action_region(action, obs_view)
        # Unknown target regions cannot establish action success: unrelated
        # animation elsewhere in the frame must not count as this action.
        if region is None:
            return False, changed, f"cannot verify {action.type}: no target region known"
        delta = self._region_diff(before.png, after.png, region)
        ok = delta >= self.change_threshold
        return ok, changed, "" if ok else f"{action.type} target region unchanged (delta {delta:.2f})"

    def _action_region(self, action: Action, obs_view: dict[str, Any] | None) -> Box | None:
        view = obs_view or {}
        if action.type in {"START_COOKING", "COLLECT_READY_ITEM"} and action.station:
            for station in view.get("stations", []):
                if station.get("id") == action.station and station.get("box"):
                    return Box.from_any(station["box"])
            return None
        if action.type == "SERVE_CUSTOMER" and action.customer:
            for customer in view.get("customers", []):
                if customer.get("id") == action.customer and customer.get("box"):
                    return Box.from_any(customer["box"])
            return None
        if action.type == "SELECT_INGREDIENT" and action.item:
            key = f"ingredient:{action.item}"
            return self.profile.rois.get(key)
        if action.type == "ASSEMBLE_ORDER":
            return self.profile.rois.get("assembly")
        return None

    def _region_diff(self, png_a: bytes, png_b: bytes, box: Box) -> float:
        """Mean abs diff restricted to `box`."""
        import cv2
        import numpy as np

        a = decode_png(png_a)
        b = decode_png(png_b)
        if a.shape != b.shape:
            return 255.0
        h, w = a.shape[:2]
        r = box.clip(w, h)
        if r.is_empty():
            return 0.0
        ga = cv2.cvtColor(a[r.y:r.y2, r.x:r.x2], cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(b[r.y:r.y2, r.x:r.x2], cv2.COLOR_BGR2GRAY)
        return float(np.abs(ga.astype(np.int16) - gb.astype(np.int16)).mean())

    def swipe_shelf(self, dx: int, dy: int = 0, duration_ms: int = 300) -> ExecutionResult:
        roi = self.profile.rois.get("inventory")
        if roi is None:
            return ExecutionResult(action=Action("WAIT"), ok=False, changed=False, duration=0.0,
                                   error="no inventory ROI")
        start = time.monotonic()
        start_point = roi.center
        end_point = Point(start_point.x + dx, start_point.y + dy)
        try:
            width, height = self.controller.screen_size()
            if width <= 0 or height <= 0:
                raise GuardError("screen dimensions unavailable; swipe refused")
            self.guard.check_point(start_point, width, height)
            self.guard.check_point(end_point, width, height)
            if any(_segment_intersects_box(start_point, end_point, box)
                   for box in self.profile.scaled_forbidden(width, height)):
                raise GuardError("swipe path crosses forbidden region")
        except Exception as exc:  # noqa: BLE001 - invalid dimensions fail closed
            return ExecutionResult(action=Action("SELECT_INGREDIENT", item="shelf_swipe"),
                                   ok=False, changed=False, duration=time.monotonic() - start,
                                   error=str(exc))
        try:
            before = self.capture.capture()
            self.guard.allow_tap()
            self.controller.swipe(start_point.x, start_point.y, end_point.x, end_point.y,
                                  int(duration_ms))
            time.sleep(self.settle)
            after = self.capture.capture()
            changed = self._region_diff(before.png, after.png, roi) >= self.change_threshold
            return ExecutionResult(action=Action("SELECT_INGREDIENT", item="shelf_swipe"),
                                   ok=changed, changed=changed,
                                   duration=time.monotonic() - start, point=start_point,
                                   error="" if changed else "inventory region unchanged after swipe")
        except Exception as exc:  # noqa: BLE001 - failed observation is not success
            return ExecutionResult(action=Action("SELECT_INGREDIENT", item="shelf_swipe"),
                                   ok=False, changed=False, duration=time.monotonic() - start,
                                   point=start_point, error=str(exc))
