"""Screen layout profiles: resolution/orientation relative ROIs.

Game mechanics are NOT guessed here. A profile only encodes *where* to look
(regions), never what the game means. Regions come from the interactive
calibration tool; the bundled template defaults are empty on purpose.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .types import Box

ROI_NAMES = (
    "customers",     # strip/bank of customer cards
    "orders",        # bubbles above customers
    "stations",      # cooking machines bank
    "progress",      # progress bars for stations
    "assembly",      # plate / prep area
    "timer",         # session countdown
    "inventory",     # ingredient shelf
    "safe",          # area where taps are always allowed
    "forbidden",     # never tap (shop/transaction buttons)
    "shortage",      # the "Bahan tidak tersedia" banner
)


@dataclass
class LayoutProfile:
    name: str = "default"
    base_width: int = 0
    base_height: int = 0
    orientation: str = "portrait"
    rois: dict[str, Box] = field(default_factory=dict)
    # named boxes: station icons, per-station progress bars, order-card meters
    anchors: dict[str, Box] = field(default_factory=dict)
    forbidden: list[Box] = field(default_factory=list)
    notes: str = ""

    # -------------------------------------------------------------- geometry
    def scale_for(self, width: int, height: int) -> tuple[float, float]:
        if not self.base_width or not self.base_height:
            return (1.0, 1.0)
        return (width / self.base_width, height / self.base_height)

    def scaled_roi(self, name: str, width: int, height: int) -> Box:
        box = self.rois.get(name)
        if box is None:
            return Box(0, 0, width, height)
        sx, sy = self.scale_for(width, height)
        return Box(int(box.x * sx), int(box.y * sy),
                   int(box.w * sx), int(box.h * sy)).clip(width, height)

    def scaled(self, box: Box, width: int, height: int) -> Box:
        sx, sy = self.scale_for(width, height)
        return Box(int(box.x * sx), int(box.y * sy),
                   int(box.w * sx), int(box.h * sy)).clip(width, height)

    def scaled_forbidden(self, width: int, height: int) -> list[Box]:
        return [self.scaled(b, width, height) for b in self.forbidden]

    def is_forbidden(self, x: int, y: int, width: int, height: int) -> bool:
        for b in self.scaled_forbidden(width, height):
            if b.x <= x < b.x2 and b.y <= y < b.y2:
                return True
        return False

    def matches_resolution(self, width: int, height: int) -> bool:
        if not self.base_width:
            return True
        return (width, height) == (self.base_width, self.base_height)

    def needs_rotation(self, width: int, height: int) -> bool:
        """True when the device is landscape but the profile was calibrated portrait."""
        profile_landscape = self.base_width > self.base_height if self.base_width else False
        device_landscape = width > height
        return profile_landscape != device_landscape

    # ------------------------------------------------------------ (de)serialise
    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_width": self.base_width,
            "base_height": self.base_height,
            "orientation": self.orientation,
            "notes": self.notes,
            "rois": {k: v.as_dict() for k, v in self.rois.items()},
            "anchors": {k: v.as_dict() for k, v in self.anchors.items()},
            "forbidden": [b.as_dict() for b in self.forbidden],
        }

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.safe_dump(self.to_dict(), sort_keys=False), encoding="utf-8")
        return p

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LayoutProfile":
        return cls(
            name=str(data.get("name", "default")),
            base_width=int(data.get("base_width") or 0),
            base_height=int(data.get("base_height") or 0),
            orientation=str(data.get("orientation", "portrait")),
            rois={k: Box.from_any(v) for k, v in (data.get("rois") or {}).items()},
            anchors={k: Box.from_any(v) for k, v in (data.get("anchors") or {}).items()},
            forbidden=[Box.from_any(v) for v in (data.get("forbidden") or [])],
            notes=str(data.get("notes", "")),
        )

    @classmethod
    def load(cls, path: str | Path) -> "LayoutProfile":
        p = Path(path)
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        return cls.from_dict(data)


def normalize_frame(png_provider, profile: LayoutProfile, target: tuple[int, int]) -> Any:
    """Rotate a screenshot so it matches the profile orientation when needed.

    `png_provider` is a FrameRecord; returns a BGR ndarray cropped/rotated to
    the profile's orientation. Uses cv2 lazily.
    """
    import cv2

    from .screen_capture import decode_png

    img = decode_png(png_provider.png)
    h, w = img.shape[:2]
    if profile.needs_rotation(w, h):
        img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    return img
