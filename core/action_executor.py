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

import inspect
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol
from uuid import uuid4

from .cooking_scheduler import Action
from .geometry import CoordinateError, FrameMapper
from .layout_profile import LayoutProfile
from .screen_capture import decode_png, diff_score, frame_image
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
    after_frame: Any | None = None
    dispatched: bool = False
    #: Wall time of the gesture itself (tap/drag/swipe sent to the device).
    #: Kept separate from verification so a report can say where an action's
    #: ~1 s actually went instead of lumping both into one number.
    dispatch_seconds: float = 0.0
    #: Wall time of settle + post-action capture + region verification.
    verify_seconds: float = 0.0
    action_id: str | None = None
    semantic_outcome: str | None = None
    visual_ok: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.as_dict(),
            "ok": self.ok,
            "changed": self.changed,
            "duration": round(self.duration, 3),
            "dispatch_seconds": round(self.dispatch_seconds, 3),
            "verify_seconds": round(self.verify_seconds, 3),
            "point": self.point.as_tuple() if self.point else None,
            "error": self.error,
            "attempts": self.attempts,
            "dispatched": self.dispatched,
            "action_id": self.action_id,
            "semantic_outcome": self.semantic_outcome,
            "visual_ok": self.visual_ok,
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
        journal: Any | None = None,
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
        self.recreate_on_serve = bool(cfg.get("recreate_on_serve", False))
        self.tap_sequence_delay = max(0.05, float(cfg.get("tap_sequence_delay_seconds", 0.12)))
        same_raw = cfg.get("tap_sequence_same_point_delay_seconds")
        self.tap_sequence_same_point_delay: float | None = (
            max(self.tap_sequence_delay, float(same_raw)) if same_raw is not None else None
        )
        self.anchors = {k: Point.from_any(v) for k, v in (anchors or {}).items()}
        self.clock = clock
        # Optional durable journal (core/action_journal.py). Absent by default so
        # the executor stays inert when nothing asks for crash recovery.
        self.journal = journal
        self._last: tuple[Point, float, tuple] | None = None
        self._in_flight: set[str] = set()
        self.log: list[ExecutionResult] = []
        self.tap_log_writer: Callable[[dict[str, Any]], None] | None = None

    # ------------------------------------------------------------- resolution
    def _target_space(self, frame: Any, obs_view: dict[str, Any] | None) -> tuple[int, int, FrameMapper | None]:
        """Return (width, height, mapper) for the space taps must be expressed in.

        Three cases, and the difference matters:

        1. No frame (caller did not supply one): ask the controller, exactly as
           before. Its answer is the device's own coordinate space.
        2. Frame in device space (the calibrated itel case): `width`/`height` come
           from the frame and no mapping is applied, so no rounding can drift.
        3. Frame in a *different* space (`meta["display_size"]` declared by a
           backend that downscaled): a `FrameMapper` is returned and every point
           is mapped before the guard sees it. An unprovable transform raises
           `CoordinateError`, which this executor treats as a refusal.

        `wm size` is deliberately not consulted for case 2/3: on this device it
        reports portrait 720x1612 while the gameplay frames are 1612x720, so it
        would invert every coordinate.
        """
        if frame is None:
            try:
                width, height = self.controller.screen_size()
            except Exception:
                width, height = (0, 0)
            return int(width), int(height), None
        width = int(getattr(frame, "width", 0) or 0)
        height = int(getattr(frame, "height", 0) or 0)
        meta = getattr(frame, "meta", None) or {}
        display = meta.get("display_size") if isinstance(meta, dict) else None
        if display:
            dw, dh = int(display[0]), int(display[1])
            return dw, dh, FrameMapper(width, height, dw, dh)
        return width, height, None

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

    def resolve_tap_sequence(self, action: Action, obs_view: dict[str, Any] | None = None) -> list[Point]:
        """Resolve an optional multi-tap burst for station filling/collection."""
        primary = self.resolve_point(action, obs_view)
        if action.type in {"COLLECT_READY_ITEM", "START_COOKING"}:
            param_seq = (action.params or {}).get("tap_sequence")
            if param_seq:
                return [Point.from_any(p) for p in param_seq]
        if action.type in {"COLLECT_READY_ITEM", "START_COOKING"} and action.station:
            for st in (obs_view or {}).get("stations", []):
                if st.get("id") == action.station and st.get("tap_sequence"):
                    return [Point.from_any(p) for p in st["tap_sequence"]]
        return [primary]

    def _serve_recreate_sequence(self, obs_view: dict[str, Any] | None, item: str | None) -> list[Point]:
        view = obs_view or {}
        seqs = view.get("recreate_sequences") or {}
        if not item or not seqs:
            return []
        pts = seqs.get(item)
        if not pts:
            from .order_detector import canonical_item

            pts = seqs.get(canonical_item(item))
        return [Point.from_any(p) for p in pts] if pts else []

    def _same_point_kwargs(self, fn: Any, delay_s: float) -> dict[str, Any]:
        if self.tap_sequence_same_point_delay is None:
            return {}
        try:
            params = inspect.signature(fn).parameters
            if "same_point_delay_s" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                return {"same_point_delay_s": max(self.tap_sequence_same_point_delay, delay_s)}
        except (TypeError, ValueError):
            pass
        return {}

    @staticmethod
    def _identity(action: Action) -> tuple:
        """What the guard compares: a gesture is only a duplicate of itself.

        The served dish is part of the identity because two different dishes can
        share one customer's drop point. Comparing only the screen point blocked
        a legitimate second serve on the 2026-11-23 round (``fries`` then
        ``soda`` at (849,236)) with ``duplicate tap suppressed``.
        """
        return (action.type, action.target_id, action.customer, action.station, action.item)

    # ---------------------------------------------------------------- execute
    def execute(self, action: Action, obs_view: dict[str, Any] | None = None,
                frame: Any | None = None) -> ExecutionResult:
        start = time.monotonic()
        action_id = uuid4().hex
        if action.type in {"WAIT", "REOBSERVE"}:
            return ExecutionResult(action=action, ok=True, changed=False, duration=0.0,
                                   action_id=action_id, error="" if action.type == "WAIT" else "reobserve")
        key = action.key()
        if key in self._in_flight:
            return ExecutionResult(action=action, ok=False, changed=False, duration=0.0,
                                   action_id=action_id, error="action already in flight (double-tap guard)")
        try:
            self.guard.check_text(action.item or "", action.customer or "", action.station or "")
            points = self.resolve_tap_sequence(action, obs_view)
            point = points[0]
        except GuardError as exc:
            res = ExecutionResult(action=action, ok=False, changed=False,
                                  duration=time.monotonic() - start, action_id=action_id, error=str(exc))
            self.log.append(res)
            return res

        width, height, mapper = self._target_space(frame, obs_view)
        source: Point | None = None
        recreate_pts: list[Point] = []
        if action.type == "SERVE_CUSTOMER" and self.serve_gesture == "drag":
            source = self._serve_source(obs_view, item=action.item)
            if (
                source is not None
                and self.recreate_on_serve
                and not (action.params or {}).get("skip_recreate")
            ):
                recreate_pts = self._serve_recreate_sequence(obs_view, action.item)
        mapped_from: dict[str, Any] | None = None
        try:
            if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
                raise GuardError("screen dimensions unavailable; gesture refused")
            # Map frame pixels → display pixels BEFORE any guard or gesture. A
            # mapper that cannot prove the transform raises CoordinateError, and
            # an unprovable coordinate is a refusal, not a best guess.
            if mapper is not None and not mapper.identical:
                mapper.validate()
                frame_points = list(points)
                mapped_points = [mapper.map_point(pt) for pt in frame_points]
                if source is not None:
                    source = mapper.map_point(source)
                recreate_pts = [mapper.map_point(pt) for pt in recreate_pts]
                mapped_from = {"frame": [mapper.frame_width, mapper.frame_height],
                               "display": [mapper.display_width, mapper.display_height],
                               "points": [p.as_tuple() for p in frame_points]}
                points = mapped_points
                point = points[0]
            for pt in points:
                self.guard.check_point(pt, width, height)
            if source is not None:
                self.guard.check_point(source, width, height)
                if any(_segment_intersects_box(source, point, box)
                       for box in self.profile.scaled_forbidden(width, height)):
                    raise GuardError("drag path crosses forbidden region")
                for pt in recreate_pts:
                    self.guard.check_point(pt, width, height)
        except (GuardError, CoordinateError) as exc:
            res = ExecutionResult(action=action, ok=False, changed=False, point=point,
                                  duration=time.monotonic() - start, action_id=action_id, error=str(exc))
            self.log.append(res)
            return res

        if self._last and self._last[0] == point and \
                self._last[2] == self._identity(action) and \
                (time.monotonic() - self._last[1]) < self.dedupe_window:
            res = ExecutionResult(action=action, ok=False, changed=False, point=point,
                                  duration=0.0, action_id=action_id, error="duplicate tap suppressed")
            self.log.append(res)
            return res

        self._in_flight.add(key)
        simulated = getattr(self.controller, "dry_run", False) is True
        journal = None if simulated else self.journal
        dispatched = False
        dispatch_attempted = False
        dispatch_seconds = 0.0
        try:
            if frame is None:
                frame = self.capture.capture()
            self.guard.allow_tap()
            # The intent goes to disk BEFORE the gesture: a crash between these
            # two lines must leave evidence that an irreversible input may have
            # been sent, so a restart can reconcile instead of repeating it.
            if journal is not None:
                journal.note_intent(action_id, action.type,
                                         point=point.as_tuple(),
                                         gesture_kind=("drag" if source is not None else "tap"))
            gesture_started = time.monotonic()
            dispatch_attempted = True
            if source is not None and recreate_pts and hasattr(self.controller, "drag_and_tap_sequence"):
                min_spacing = max(0.05, (1.0 / max(1, self.guard.max_taps_per_second)) - 0.05)
                delay_s = max(self.tap_sequence_delay, min_spacing)
                drag_tap_fn = self.controller.drag_and_tap_sequence
                drag_tap_fn(
                    source.x, source.y, point.x, point.y,
                    duration_ms=int(self.drag_duration_ms),
                    taps=[(p.x, p.y) for p in recreate_pts],
                    post_drag_delay_s=0.08,
                    delay_s=delay_s,
                    **self._same_point_kwargs(drag_tap_fn, delay_s),
                )
                gesture = "drag_and_tap_sequence"
            elif source is not None:
                self.controller.drag(source.x, source.y, point.x, point.y,
                                     int(self.drag_duration_ms))
                gesture = "drag"
            elif len(points) > 1 and hasattr(self.controller, "tap_sequence"):
                min_spacing = max(0.05, (1.0 / max(1, self.guard.max_taps_per_second)) - 0.05)
                delay_s = max(self.tap_sequence_delay, min_spacing)
                tap_seq_fn = self.controller.tap_sequence
                tap_seq_fn(
                    [(p.x, p.y) for p in points],
                    delay_s=delay_s,
                    **self._same_point_kwargs(tap_seq_fn, delay_s),
                )
                gesture = "tap_sequence"
            else:
                self.controller.tap(point.x, point.y)
                gesture = "tap"
            self._last = (point, time.monotonic(), self._identity(action))
            dispatched = not simulated
            dispatch_seconds = time.monotonic() - gesture_started
            if journal is not None:
                # "The gesture call returned" is not "the game reacted".
                journal.note_dispatched(action_id, action.type, ok=True,
                                             gesture=gesture,
                                             dispatch_seconds=round(dispatch_seconds, 3))
            if self.tap_log_writer:
                payload: dict[str, Any] = {
                    "action": action.as_dict(),
                    "action_id": action_id,
                    "point": point.as_tuple(),
                    "source": source.as_tuple() if source else None,
                    "gesture": gesture,
                    "dispatched": dispatched,
                }
                if mapped_from is not None:
                    payload["mapped_from"] = mapped_from
                if gesture == "tap_sequence":
                    payload["tap_sequence"] = [p.as_tuple() for p in points]
                elif gesture == "drag_and_tap_sequence":
                    payload["recreate_sequence"] = [p.as_tuple() for p in recreate_pts]
                self.tap_log_writer(payload)
            settle = (
                self.settle
                if gesture == "drag_and_tap_sequence"
                else (max(self.settle, 0.25) if action.type == "SERVE_CUSTOMER" else self.settle)
            )
            verify_started = time.monotonic()
            time.sleep(settle)
            after = self.capture.capture()
            ok, changed, note = self._verify(action, obs_view, frame, after)
            verify_seconds = time.monotonic() - verify_started
            if journal is not None:
                if action.type == "SERVE_CUSTOMER":
                    journal.note_visual(action_id, action.type, changed, note)
                else:
                    journal.note_verified(action_id, action.type, verified=ok,
                                               reason=note, changed=changed)
            semantic_required = action.type == "SERVE_CUSTOMER"
            res = ExecutionResult(action=action, ok=ok and not semantic_required,
                                  visual_ok=ok, changed=changed, point=point,
                                  duration=time.monotonic() - start, error="" if ok else note,
                                  after_frame=after, dispatched=dispatched, action_id=action_id,
                                  dispatch_seconds=dispatch_seconds,
                                  verify_seconds=verify_seconds)
            self.log.append(res)
            return res
        except Exception as exc:  # noqa: BLE001 - surface as failed action
            if journal is not None and dispatch_attempted and not dispatched:
                journal.note_dispatch_uncertain(action_id, action.type, error=str(exc))
            res = ExecutionResult(action=action, ok=False, changed=False, point=point,
                                  duration=time.monotonic() - start, error=str(exc),
                                  dispatched=dispatched, action_id=action_id,
                                  dispatch_seconds=dispatch_seconds)
            self.log.append(res)
            return res
        finally:
            self._in_flight.discard(key)
            if len(self.log) > 500:
                self.log = self.log[-250:]

    # ------------------------------------------------------------- verify
    def _serve_source(self, obs_view: dict[str, Any] | None, item: str | None = None) -> Point | None:
        """Where the finished dish is drawn: per-item calibrated ready slot or anchor."""
        view = obs_view or {}
        ready_sources = view.get("ready_sources") or {}
        if item and ready_sources:
            pts = ready_sources.get(item)
            if not pts:
                from .order_detector import canonical_item

                pts = ready_sources.get(canonical_item(item))
            if pts:
                return Point.from_any(pts[0])
        if item and f"serve_source:{item}" in self.anchors:
            return self.anchors[f"serve_source:{item}"]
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
        # frame_image(), not `.png`: a streaming provider leaves png empty and
        # carries the pixels in bgr. Decoding the empty bytes raised
        # `!buf.empty()` inside cv2.imdecode, which crashed serve verification.
        before_img, after_img = frame_image(before), frame_image(after)
        changed = diff_score(before_img, after_img) >= self.change_threshold
        region = self._action_region(action, obs_view)
        # Unknown target regions cannot establish action success: unrelated
        # animation elsewhere in the frame must not count as this action.
        if region is None:
            return False, changed, f"cannot verify {action.type}: no target region known"
        delta = self._region_diff(before_img, after_img, region)
        ok = delta >= self.change_threshold
        return ok, changed, "" if ok else f"{action.type} target region unchanged (delta {delta:.2f})"

    def _action_region(self, action: Action, obs_view: dict[str, Any] | None) -> Box | None:
        view = obs_view or {}
        if action.type in {"START_COOKING", "COLLECT_READY_ITEM"}:
            station_ids = (action.params or {}).get("stations")
            if station_ids:
                wanted = set(station_ids)
                boxes = [
                    Box.from_any(station["box"])
                    for station in view.get("stations", [])
                    if station.get("id") in wanted and station.get("box")
                ]
                if boxes:
                    return Box.bounding(boxes)
            if action.station:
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

    def _region_diff(self, png_a, png_b, box: Box) -> float:
        """Mean abs diff restricted to `box`.

        Accepts PNG bytes OR decoded arrays: a streaming provider hands over
        pixels with an empty `png`, and decoding those bytes crashed verification.
        """
        import cv2
        import numpy as np

        a = png_a if hasattr(png_a, "shape") else decode_png(png_a)
        b = png_b if hasattr(png_b, "shape") else decode_png(png_b)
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
            changed = self._region_diff(frame_image(before), frame_image(after), roi) >= self.change_threshold
            return ExecutionResult(action=Action("SELECT_INGREDIENT", item="shelf_swipe"),
                                   ok=changed, changed=changed,
                                   duration=time.monotonic() - start, point=start_point,
                                   error="" if changed else "inventory region unchanged after swipe")
        except Exception as exc:  # noqa: BLE001 - failed observation is not success
            return ExecutionResult(action=Action("SELECT_INGREDIENT", item="shelf_swipe"),
                                   ok=False, changed=False, duration=time.monotonic() - start,
                                   point=start_point, error=str(exc))
