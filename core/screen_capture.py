"""Screen capture backends: ADB screencap (default) and scrcpy window grab.

Both return `FrameRecord` objects with PNG bytes so the rest of the pipeline
is backend agnostic and fully replayable offline.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Protocol

from .types import FrameRecord, wall
from .timing import Clock

try:  # numpy/cv2 are optional so pure-tooling code works without them
    import numpy as np
except Exception:  # pragma: no cover - numpy is a hard dep in requirements
    np = None  # type: ignore


def decode_png(png: bytes):
    """Decode PNG bytes into a BGR ndarray. Raises if cv2 is unavailable."""
    import cv2

    buf = np.frombuffer(png, dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("failed to decode PNG frame")
    return img


def encode_png(img) -> bytes:
    import cv2

    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError("failed to encode PNG frame")
    return buf.tobytes()


def image_size(png: bytes) -> tuple[int, int]:
    """Read width/height straight from the PNG IHDR chunk (no cv2 needed)."""
    if len(png) < 33 or png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    w = int.from_bytes(png[16:20], "big")
    h = int.from_bytes(png[20:24], "big")
    return w, h


class CaptureBackend(Protocol):
    name: str

    def capture(self) -> FrameRecord:
        ...


@dataclass
class AdbCapture:
    controller: object  # AdbController (duck-typed to keep import cycle free)
    name: str = "adb"
    fallback_to_file: bool = True
    clock: Clock | None = None
    use_raw: bool = False

    def capture(self) -> FrameRecord:
        t0 = time.monotonic()
        if self.use_raw and hasattr(self.controller, "screencap_raw_bgr"):
            try:
                import cv2

                bgr = self.controller.screencap_raw_bgr()
                ok, buf = cv2.imencode(".png", bgr, [int(cv2.IMWRITE_PNG_COMPRESSION), 1])
                if ok:
                    png = buf.tobytes()
                    h, w = bgr.shape[:2]
                    return FrameRecord(
                        png=png,
                        timestamp=wall(),
                        width=w,
                        height=h,
                        source="adb-raw",
                        meta={"latency": round(time.monotonic() - t0, 4)},
                    )
            except Exception:
                pass
        try:
            png = self.controller.screencap_png()
            source = "adb"
        except Exception:
            if not self.fallback_to_file:
                raise
            png = self.controller.screencap_file("", )
            source = "adb-file"
        w, h = image_size(png)
        rec = FrameRecord(png=png, timestamp=wall(), width=w, height=h, source=source,
                          meta={"latency": round(time.monotonic() - t0, 4)})
        return rec


class ScrcpyScrollCapture:
    """Grabs the scrcpy window via grim/maim when scrcpy is already running.

    This is a preview convenience only: it depends on a Wayland screenshot
    tool and a window title match, so ADB stays the authoritative backend.
    """

    name = "scrcpy"

    def __init__(self, window_title: str = "scrcpy", tool: str | None = None):
        self.window_title = window_title
        self.tool = tool or next((t for t in ("grim", "maim") if shutil.which(t)), "")

    def available(self) -> bool:
        return bool(self.tool)

    def capture(self) -> FrameRecord:
        if not self.tool:
            raise RuntimeError("no grim/maim found; install grim for scrcpy-window capture")
        if self.tool == "grim":
            png = self._grim_window()
        else:
            png = self._maim_window()
        w, h = image_size(png)
        return FrameRecord(png=png, timestamp=wall(), width=w, height=h, source="scrcpy")

    def _grim_window(self) -> bytes:
        # `grim -g "$(swaymsg -t get_tree ...)"` is fragile; use slurp-free full capture.
        proc = subprocess.run([self.tool, "-t", "png", "-"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=5, check=False)
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"grim failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
        return proc.stdout

    def _maim_window(self) -> bytes:
        proc = subprocess.run([self.tool, "-i", self.window_title, "-s"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=5, check=False)
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"maim failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
        return proc.stdout


class StaticCapture:
    """Replays a fixed sequence of PNGs. Used by tests and replay_session."""

    name = "static"

    def __init__(self, frames: list[bytes], loop: bool = True):
        if not frames:
            raise ValueError("StaticCapture needs at least one frame")
        self.frames = list(frames)
        self.loop = loop
        self.index = 0

    def capture(self) -> FrameRecord:
        if self.index >= len(self.frames):
            if not self.loop:
                raise StopIteration("no more frames")
            self.index = 0
        png = self.frames[self.index]
        self.index += 1
        w, h = image_size(png)
        return FrameRecord(png=png, timestamp=wall(), width=w, height=h, source="static")


def build_capture(config, controller=None) -> CaptureBackend:
    backend = (config.get("capture.backend") or "adb").lower()
    if backend == "scrcpy":
        return ScrcpyScrollCapture()
    if backend == "static":
        raise ValueError("static backend needs explicit frames; use StaticCapture directly")
    if controller is None:
        raise ValueError("adb capture requires an AdbController")
    return AdbCapture(
        controller=controller,
        fallback_to_file=True,
        use_raw=bool(config.get("capture.raw_screencap", False)),
    )


def crop_png(png: bytes, box) -> bytes:
    """Crop a PNG to `box` (Box or dict). Handy for template harvesting."""
    import cv2

    img = decode_png(png)
    b = box
    x, y, w, h = (b.x, b.y, b.w, b.h) if hasattr(b, "x") else (b["x"], b["y"], b["w"], b["h"])
    h_img, w_img = img.shape[:2]
    x = max(0, min(x, w_img)); y = max(0, min(y, h_img))
    w = max(1, min(w, w_img - x)); h = max(1, min(h, h_img - y))
    return encode_png(img[y:y + h, x:x + w])


def diff_score(png_a: bytes, png_b: bytes) -> float:
    """Mean absolute difference in 0-255 space, on a downscaled grayscale pair.

    Cheap enough on an i5-6200U: ~2ms for 720p screenshots.
    """
    import cv2

    a = decode_png(png_a)
    b = decode_png(png_b)
    if a.shape != b.shape:
        return 255.0
    ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
    ga = cv2.resize(ga, (160, 90), interpolation=cv2.INTER_AREA)
    gb = cv2.resize(gb, (160, 90), interpolation=cv2.INTER_AREA)
    return float(np.abs(ga.astype(np.int16) - gb.astype(np.int16)).mean())


def wait_for_change(get_png, previous: bytes, threshold: float = 2.0,
                    timeout: float = 1.5, poll: float = 0.1) -> tuple[bytes, float, bool]:
    """Poll screenshots until the frame differs from `previous`."""
    deadline = time.monotonic() + timeout
    latest = previous
    best = 0.0
    while time.monotonic() < deadline:
        time.sleep(poll)
        latest = get_png()
        best = diff_score(previous, latest)
        if best >= threshold:
            return latest, best, True
    return latest, best, False
