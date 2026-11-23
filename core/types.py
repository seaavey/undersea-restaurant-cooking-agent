"""Shared contract types: detection confidence, frame records, ROIs.

Everything measured off a screenshot carries a confidence score. Anything
below the configured threshold must never be turned into an action.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


def now() -> float:
    return time.monotonic()

def wall() -> float:
    return time.time()


@dataclass(frozen=True)
class Point:
    x: int
    y: int

    def as_tuple(self) -> tuple[int, int]:
        return (self.x, self.y)

    @classmethod
    def from_any(cls, value: Any) -> "Point":
        if isinstance(value, Point):
            return value
        if isinstance(value, dict):
            return cls(int(value["x"]), int(value["y"]))
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return cls(int(value[0]), int(value[1]))
        raise ValueError(f"cannot build Point from {value!r}")


@dataclass(frozen=True)
class Box:
    """Axis aligned rectangle in screenshot pixel coordinates."""

    x: int
    y: int
    w: int
    h: int

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h

    @property
    def center(self) -> Point:
        return Point(self.x + self.w // 2, self.y + self.h // 2)

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    def as_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}

    def clip(self, width: int, height: int) -> "Box":
        x = max(0, min(self.x, width))
        y = max(0, min(self.y, height))
        w = max(0, min(self.x + self.w, width) - x)
        h = max(0, min(self.y + self.h, height) - y)
        return Box(x, y, w, h)

    def is_empty(self) -> bool:
        return self.w <= 0 or self.h <= 0

    @classmethod
    def from_any(cls, value: Any) -> "Box":
        if isinstance(value, Box):
            return value
        if isinstance(value, dict):
            return cls(int(value["x"]), int(value["y"]), int(value["w"]), int(value["h"]))
        if isinstance(value, (list, tuple)) and len(value) == 4:
            return cls(*(int(v) for v in value))
        raise ValueError(f"cannot build Box from {value!r}")

    @classmethod
    def bounding(cls, boxes: list["Box"]) -> "Box":
        if not boxes:
            raise ValueError("no boxes")
        x1 = min(b.x for b in boxes)
        y1 = min(b.y for b in boxes)
        x2 = max(b.x2 for b in boxes)
        y2 = max(b.y2 for b in boxes)
        return cls(x1, y1, x2 - x1, y2 - y1)


@dataclass
class Detection:
    """One recognised thing on screen plus the confidence behind it."""

    kind: str
    label: str
    confidence: float
    box: Box | None = None
    point: Point | None = None
    count: int = 1
    source: str = "template"
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "confidence": round(float(self.confidence), 4),
            "box": self.box.as_dict() if self.box else None,
            "point": self.point.as_tuple() if self.point else None,
            "count": self.count,
            "source": self.source,
            "extra": self.extra,
        }


@dataclass
class FrameRecord:
    """A captured screen plus metadata. `png` is PNG-encoded bytes.

    `bgr` carries the decoded array when the capture backend already had it (the
    raw-screencap path). Consumers that only need pixels should use `bgr` and
    skip re-decoding the PNG: the encode/decode round trip cost ~0.18 s per tick
    on the itel P661N.

    A backend that already holds pixels may leave `png` empty and encode lazily
    via `as_png()`. That matters: `cv2.imencode('.png', 1612x720, compression=1)`
    measured **124.9 ms p50** on this host, and the streaming provider was paying
    it on every frame purely so a recorder *might* want bytes. Vision reads
    `bgr`; only `as_png()` callers pay the encode, once, cached.
    """

    png: bytes
    timestamp: float
    width: int = 0
    height: int = 0
    source: str = "adb"
    meta: dict[str, Any] = field(default_factory=dict)
    bgr: Any | None = None
    _png_cache: bytes | None = field(default=None, repr=False, compare=False)

    def as_png(self) -> bytes:
        """Return PNG bytes, encoding from `bgr` once if they are not present.

        The encode is cached on the instance, so a recorder that writes the same
        frame twice does not pay 124 ms twice. Existing `png` bytes are returned
        untouched — an ADB frame is already encoded and must not be re-encoded.
        """
        if self._png_cache is not None:
            return self._png_cache
        import cv2
        from .screen_capture import decode_png, image_size

        if self.png:
            try:
                image_size(self.png)
                decode_png(self.png)
            except (ValueError, cv2.error):
                if self.bgr is None:
                    raise ValueError("frame contains an invalid PNG") from None
            else:
                self._png_cache = self.png
                return self.png
        shape = getattr(self.bgr, "shape", ())
        if (len(shape) != 3 or shape[2] != 3 or not shape[0] or not shape[1]
                or getattr(self.bgr, "dtype", None) != "uint8"):
            raise ValueError("frame has no valid BGR pixels")
        try:
            ok, encoded = cv2.imencode(".png", self.bgr,
                                       [int(cv2.IMWRITE_PNG_COMPRESSION), 1])
        except cv2.error as exc:
            raise ValueError("failed to encode frame to PNG") from exc
        if not ok:
            raise ValueError("failed to encode frame to PNG")
        data = encoded.tobytes()
        self._png_cache = data
        self.png = data
        return data

    def as_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "width": self.width,
            "height": self.height,
            "source": self.source,
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], png: bytes) -> "FrameRecord":
        return cls(
            png=png,
            timestamp=float(data.get("timestamp", 0.0)),
            width=int(data.get("width", 0)),
            height=int(data.get("height", 0)),
            source=str(data.get("source", "recording")),
            meta=dict(data.get("meta") or {}),
        )
