"""Frame → Android-display coordinate mapping.

A capture backend may deliver frames at a size that differs from the physical
display Android reports (`wm size`), because scrcpy can downscale
(`--max-size`), the device can rotate, or a future backend might crop. Taps are
sent in *display* coordinates, so every point taken from a detected box has to
be mapped before it reaches `SafetyGuard`/`AdbController`.

The mapping is deliberately fail-closed
---------------------------------------
`FrameMapper.map_point` raises `CoordinateError` whenever the transform cannot be
proven:

* the frame size is unknown or non-positive,
* the display size is unknown or non-positive,
* the aspect ratio differs from the display's (cropping or letterboxing was
  observed and this mapper is not allowed to guess the offset),
* the point lies outside the frame.

A refusal is always the correct answer for "I cannot prove where this pixel is
on the phone", because the alternative is a tap at a plausible-looking but wrong
coordinate. Callers must treat `CoordinateError` exactly like a guard rejection.

Rounding
--------
Points map with `floor` on the origin and rounding on the extent, matching how
`LayoutProfile.scaled_*` builds boxes, so a mapped point at the exact right/bottom
edge stays inside the target pixel. The identity case (frame size == display
size) returns the input unchanged; that is the calibrated reference Android device case and it
must not acquire any rounding drift.
"""

from __future__ import annotations

from dataclasses import dataclass

from .types import Box, Point


class CoordinateError(RuntimeError):
    """The frame→display transform cannot be proven; refuse the gesture."""


@dataclass(frozen=True)
class FrameMapper:
    """Maps points/boxes from a capture frame's pixel space to display pixels.

    `frame_width`/`frame_height` describe the pixels the vision pipeline saw.
    `display_width`/`display_height` describe the phone's physical display, i.e.
    the coordinate space `adb shell input tap` accepts.
    """

    frame_width: int
    frame_height: int
    display_width: int
    display_height: int
    #: Tolerated |ratio_x - ratio_y| before the frame is considered letterboxed.
    aspect_tolerance: float = 0.02

    # ------------------------------------------------------------------ checks
    def _require_geometry(self) -> None:
        if self.frame_width <= 0 or self.frame_height <= 0:
            raise CoordinateError(
                f"frame size unknown ({self.frame_width}x{self.frame_height}); gesture refused")
        if self.display_width <= 0 or self.display_height <= 0:
            raise CoordinateError(
                f"display size unknown ({self.display_width}x{self.display_height}); "
                "gesture refused")

    @property
    def identical(self) -> bool:
        return (self.frame_width, self.frame_height) == (self.display_width,
                                                        self.display_height)

    def scale(self) -> tuple[float, float]:
        self._require_geometry()
        sx = self.display_width / self.frame_width
        sy = self.display_height / self.frame_height
        return sx, sy

    def validate(self) -> None:
        """Raise unless the frame is a faithful (un-cropped) view of the display."""
        sx, sy = self.scale()
        if abs(sx - sy) > self.aspect_tolerance:
            raise CoordinateError(
                f"frame {self.frame_width}x{self.frame_height} has a different aspect "
                f"ratio from display {self.display_width}x{self.display_height} "
                f"(scale {sx:.4f}x{sy:.4f}); cropping/letterboxing is unproven")

    # ----------------------------------------------------------------- mapping
    def map_point(self, point: Point | tuple[int, int]) -> Point:
        pt = point if isinstance(point, Point) else Point(int(point[0]), int(point[1]))
        self._require_geometry()
        if not (0 <= pt.x < self.frame_width and 0 <= pt.y < self.frame_height):
            raise CoordinateError(
                f"point ({pt.x},{pt.y}) outside frame "
                f"{self.frame_width}x{self.frame_height}")
        if self.identical:
            return pt
        self.validate()
        sx, sy = self.scale()
        # Clamp after mapping: a clamped point is still inside the display, and
        # the guard's bounds check runs again on the mapped value.
        x = min(self.display_width - 1, max(0, int(pt.x * sx)))
        y = min(self.display_height - 1, max(0, int(pt.y * sy)))
        return Point(x, y)

    def map_box(self, box: Box) -> Box:
        self._require_geometry()
        if self.identical:
            return box
        self.validate()
        sx, sy = self.scale()
        x = int(box.x * sx)
        y = int(box.y * sy)
        w = max(1, int(round(box.w * sx)))
        h = max(1, int(round(box.h * sy)))
        return Box(x, y, w, h).clip(self.display_width, self.display_height)

    def describe(self) -> dict[str, object]:
        """Audit payload: what was mapped, and whether it was a no-op."""
        try:
            sx, sy = self.scale()
        except CoordinateError:
            return {"frame": [self.frame_width, self.frame_height],
                    "display": [self.display_width, self.display_height],
                    "valid": False}
        return {"frame": [self.frame_width, self.frame_height],
                "display": [self.display_width, self.display_height],
                "scale": [round(sx, 6), round(sy, 6)],
                "identity": self.identical,
                "valid": abs(sx - sy) <= self.aspect_tolerance}


def mapper_for(frame, display_size: tuple[int, int] | None) -> FrameMapper | None:
    """Build a mapper from a FrameRecord and the display size, or None.

    None means "no mapping information available", which the caller must treat as
    "cannot prove coordinates" unless the frame is already in display space. The
    caller decides that; this helper never invents a display size.
    """
    width = int(getattr(frame, "width", 0) or 0)
    height = int(getattr(frame, "height", 0) or 0)
    if display_size is None:
        return None
    dw, dh = display_size
    return FrameMapper(width, height, int(dw), int(dh))
