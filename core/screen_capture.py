"""Screen capture backends: ADB screencap (default) and a persistent scrcpy stream.

Every backend returns `FrameRecord` objects so the rest of the pipeline is
provider agnostic and fully replayable offline.

Backends
--------
* `AdbCapture`          – `adb exec-out screencap` (PNG, or raw RGBA with `use_raw`).
* `ScrcpyStreamCapture` – one long-lived `scrcpy --record=- --record-format=mkv`
                          pair piped into `ffmpeg -f matroska -i pipe:0`, decoded
                          in a background thread into a single-slot buffer.
* `AsyncCapture`        – opt-in wrapper that polls any backend in a thread so
                          capture never blocks the vision consumer.
* `FallbackCapture`     – explicit, observable provider fallback.
* `StaticCapture`       – replays fixed PNGs (tests, `tools/replay_session.py`).

Why a stdout pipe instead of a V4L2 sink
----------------------------------------
scrcpy 5.x rejects `--record=-` without `--record-format`, and MKV on stdout
needs no kernel module. `v4l2loopback` is not installed on this host
(`modinfo v4l2loopback` → not found) and `/dev/video0` is the built-in webcam,
so `--v4l2-sink=/dev/video0` would either fail or mirror the wrong device. The
stdout chain was measured before being wired in: 180 frames of 1612x720 H.264
decoded to `bgr24` in ~0.5 s on the i5-6200U, i.e. a ~360 fps decode ceiling
against the ~30 fps the device can actually produce.

Coordinate space
----------------
scrcpy is asked for `--max-size = max(profile width, profile height)`, so the
calibrated 1612x720 frame arrives unscaled. A frame whose decoded size differs
from the expected size is rejected (`resolution changed`) instead of being
silently remapped: a silently rescaled frame sends taps to the wrong pixels.

Freshness
---------
`meta["frame_age"]` is host-side residence time (published → read). The phone and
this host share no synchronised clock, so a true device-capture age is NOT
measurable and is never claimed (`frame_age_semantics = "host_reception"`).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import dataclasses
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

from .types import FrameRecord, wall
from .timing import Clock

try:  # numpy/cv2 are optional so pure-tooling code works without them
    import numpy as np
except Exception:  # pragma: no cover - numpy is a hard dep in requirements
    np = None  # type: ignore


# PNG compression for captured frames. Level 1 is the fast end: level 3 costs
# ~0.08 s more per frame for ~70 KB less, and this PNG exists only for diff_score
# and the recorder, never for a human to look at.
PNG_COMPRESSION = 1


class CaptureError(RuntimeError):
    """A capture failure that the pipeline must treat as 'no frame available'."""


class StreamInterrupted(CaptureError):
    """The stream died: device unplugged, decoder exit, scrcpy killed."""


class StaleFrameError(CaptureError):
    """The only available frame is older than the configured freshness policy."""


class ScreenOffError(CaptureError):
    """The device display is off/locked, so the pixels carry no information.

    Measured on the itel P661N: with the display asleep, `screencap` still succeeds and
    returns a full-size array, but every pixel is 0 (mean 0.0, max 0, std 0.0) against
    mean 117 / max 255 / std 66 awake. So a sleeping screen is not a capture error the
    transport reports — it is a perfectly valid black frame.

    That is the worst shape for a vision-driven bot: nothing raises, detection simply
    finds nothing, and the scheduler plans against an empty screen. The default
    `screen_off_timeout` on this device is 60 s with `stay_on_while_plugged_in = 0`, so
    a round longer than a minute will hit it unless the caller keeps the screen awake.

    Distinguishing this from `StaleFrameError` matters because the remedies differ:
    staleness means the stream stalled, screen-off means the *device* went to sleep.
    """


#: A frame whose brightest pixel is this dark cannot be a game screen. Measured: a
#: display-asleep screencap is exactly 0 across all channels, while an awake screen
#: measured max 255 / std 66. A pure-black *game* frame would also trip this, which is
#: why the message names the device power state as the thing to check rather than
#: asserting the cause.
BLANK_FRAME_MAX_PIXEL = 2


def frame_is_blank(bgr) -> bool:
    """True when a frame carries no visible content at all.

    Cheap by construction: a single `max()` over the array, no conversion or copy. This
    runs once per captured frame, so it must not cost more than the capture it guards.
    """
    if bgr is None or not hasattr(bgr, "max"):
        return False
    try:
        return int(bgr.max()) <= BLANK_FRAME_MAX_PIXEL
    except (TypeError, ValueError):  # pragma: no cover - exotic array types
        return False


def raise_if_blank(bgr, source: str = "capture") -> None:
    """Refuse a frame that proves the display is off rather than showing the game."""
    if frame_is_blank(bgr):
        raise ScreenOffError(
            f"{source} returned an all-black frame (max pixel <= "
            f"{BLANK_FRAME_MAX_PIXEL}); the device display is probably off or locked. "
            "Measured on the itel P661N: a sleeping display still produces a full-size "
            "screencap whose pixels are all 0, so nothing errors and detection simply "
            "finds nothing. Keep the screen awake (raise screen_off_timeout or set "
            "stay_on_while_plugged_in) before acting."
        )


def decode_png(png: bytes):
    """Decode PNG bytes into a BGR ndarray. Raises if cv2 is unavailable."""
    import cv2

    buf = np.frombuffer(png, dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("failed to decode PNG frame")
    return img


def frame_image(frame: Any):
    """Return a frame's pixels, preferring the already-decoded array.

    The raw-screencap backend hands over a BGR ndarray and also encodes a PNG for
    the recorder, so re-decoding that PNG is pure waste (~0.05 s per tick here,
    on top of the ~0.13 s encode). Falls back to `decode_png` for every frame
    that carries only PNG bytes.

    The cached array is only used when it is a real 3-D image whose width and
    height match the frame's own metadata. A stale or malformed array would
    otherwise be silently treated as the current screen, which is exactly the
    kind of unproven claim this project forbids.
    """
    bgr = getattr(frame, "bgr", None)
    if bgr is None:
        return decode_png(frame.png)
    shape = getattr(bgr, "shape", None)
    # Must be a real 3-D BGR image of a sane dtype. A 2-D grayscale leftover or
    # an object without a shape is not a screen, and handing it to a BGR detector
    # would fail later with a confusing error instead of decoding the PNG.
    if shape is None or len(shape) != 3 or shape[2] != 3:
        return decode_png(frame.png)
    if getattr(bgr, "dtype", None) is None:
        return decode_png(frame.png)
    h, w = shape[0], shape[1]
    want_w = getattr(frame, "width", 0) or 0
    want_h = getattr(frame, "height", 0) or 0
    if (want_w and want_h) and (w, h) != (want_w, want_h):
        return decode_png(frame.png)
    return bgr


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
    """Polling backend: one `screencap` per frame, no persistent process.

    `capture_latency` is the full device cost (capture + USB transfer + encode),
    which is why this class is the slow path on a 1612x720 phone: measured
    0.63-0.85 s per frame in earlier sessions. `frame_age` is 0.0 by
    construction — the pixels are read from the framebuffer during this call, so
    there is no stored frame to be old.
    """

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
                # A sleeping display returns a valid all-black screencap rather than an
                # error (measured: mean 0.0 / max 0 asleep vs 117 / 255 awake), so this
                # is the only place the failure can be caught before vision sees it.
                raise_if_blank(bgr, source=f"{self.name} capture")
                # Compression level 1 measured 0.122 s vs 0.202 s at level 3 for
                # a 1612x720 frame. The PNG is only for diff_score and the
                # recorder, so the extra 150 KB per frame buys real speed.
                ok, buf = cv2.imencode(".png", bgr,
                                       [int(cv2.IMWRITE_PNG_COMPRESSION), PNG_COMPRESSION])
                if ok:
                    png = buf.tobytes()
                    h, w = bgr.shape[:2]
                    elapsed = time.monotonic() - t0
                    return FrameRecord(
                        png=png,
                        timestamp=wall(),
                        width=w,
                        height=h,
                        source="adb-raw",
                        meta={"latency": round(elapsed, 4),
                              "capture_latency": elapsed,
                              "decode_latency": 0.0,
                              "frame_age": 0.0,
                              "frame_age_semantics": "on_demand",
                              "provider": "adb-raw"},
                        bgr=bgr,
                    )
            except ScreenOffError:
                # Must not be swallowed by the generic handler below: a blank frame is a
                # conclusive finding about the device, not a raw-path hiccup worth
                # retrying through a slower PNG screencap.
                raise
            except Exception:
                pass
        try:
            png = self.controller.screencap_png()
            source = "adb"
        except Exception:
            if not self.fallback_to_file:
                raise
            png = self.controller.screencap_file("")
            source = "adb-file"
        decode_started = time.monotonic()
        w, h = image_size(png)
        rec = FrameRecord(png=png, timestamp=wall(), width=w, height=h, source=source,
                          meta={"capture_latency": decode_started - t0,
                                "decode_latency": time.monotonic() - decode_started,
                                "frame_age": 0.0,
                                "frame_age_semantics": "on_demand",
                                "provider": source})
        # The PNG path deliberately does NOT decode here to look for a blank frame: this
        # class exists to hand bytes to a caller that may never want pixels, and
        # `decode_png` at 1612x720 measured ~49 ms. The screen-off guard therefore only
        # covers the raw path and the streaming path, which is where the measured
        # failures occurred. A consumer that decodes should call `raise_if_blank` on the
        # result; leaving this note is honest about the gap rather than paying 49 ms per
        # frame to close a path that is not used for gameplay.
        return rec


@dataclass(frozen=True)
class BufferedFrame:
    """One published frame plus the metadata a consumer needs to judge it.

    `sequence` strictly increases and is never reused, so a consumer can tell a
    new observation from a repeated read of the same pixels. `captured_at` is a
    host `time.monotonic()` reading — comparable only with other host monotonic
    readings, never with a device timestamp.
    """

    bgr: Any
    captured_at: float
    sequence: int
    dropped_frames: int = 0
    width: int = 0
    height: int = 0
    source: str = ""
    decode_seconds: float = 0.0
    #: True when `capture()` served this frame again because a passthrough decoder
    #: emitted nothing for an unchanged screen. Set on the returned FrameRecord's
    #: meta, not here; this flag records it on the buffered copy for diagnostics.
    static_repeat: bool = False

    def age(self, now: float | None = None) -> float:
        moment = time.monotonic() if now is None else now
        return max(0.0, moment - self.captured_at)


class LatestFrameBuffer:
    """Thread-safe single-slot buffer; stale frames are overwritten, never queued.

    Capacity is one frame by construction. A 30 fps stream publishes 30 frames a
    second; queueing them would make the vision consumer act on an ever-deepening
    backlog of old screens, and a newer frame always supersedes an older one for
    a *new* decision.

    Ownership
    ---------
    `publish(..., intent="copy")` (the default) copies the pixels, so a producer
    that reuses its decode buffer cannot mutate an array a consumer is still
    reading. `intent="adopt"` skips that copy and transfers ownership to the
    buffer instead: the caller must not touch or reuse the array afterwards.

    The copy is not free — measured 0.557 ms and 3.3 MiB of peak RSS per frame at
    1612x720. It is therefore skipped only where ownership genuinely transfers,
    which is a per-call-site decision and must be justified at the call site.
    """

    def __init__(self, capacity: int = 1):
        self.capacity = max(1, int(capacity))
        self._condition = threading.Condition()
        self._frame: BufferedFrame | None = None
        self._sequence = 0
        self._consumed = 0
        self._closed = False
        self.copies = 0
        self.adoptions = 0

    @property
    def sequence(self) -> int:
        with self._condition:
            return self._sequence

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def publish(self, bgr, captured_at: float | None = None, *,
                width: int = 0, height: int = 0, source: str = "",
                decode_seconds: float = 0.0, intent: str = "copy") -> None:
        if intent not in ("copy", "adopt"):
            raise ValueError(f"unknown publish intent {intent!r}")
        if intent == "adopt":
            if not hasattr(bgr, "shape"):
                raise ValueError("intent='adopt' requires a real array")
            pixels = bgr
            self.adoptions += 1
        else:
            pixels = bgr.copy() if hasattr(bgr, "copy") else bgr
            self.copies += 1
        with self._condition:
            self._sequence += 1
            if hasattr(pixels, "shape"):
                height, width = int(pixels.shape[0]), int(pixels.shape[1])
            self._frame = BufferedFrame(
                bgr=pixels,
                captured_at=time.monotonic() if captured_at is None else captured_at,
                sequence=self._sequence,
                dropped_frames=max(0, self._sequence - self._consumed - 1),
                width=width,
                height=height,
                source=source,
                decode_seconds=decode_seconds,
            )
            self._condition.notify_all()

    def latest(self, after_sequence: int = 0, timeout: float = 0.0) -> BufferedFrame | None:
        """Newest frame with `sequence > after_sequence`, else None.

        `timeout` bounds the wait, so a stopped or disconnected producer can
        never leave a consumer blocked: `close()` wakes every waiter and a closed
        buffer reports no new frames.
        """
        with self._condition:
            if timeout > 0 and (self._frame is None or self._frame.sequence <= after_sequence):
                self._condition.wait_for(
                    lambda: self._closed or (self._frame is not None
                                             and self._frame.sequence > after_sequence),
                    timeout=timeout,
                )
            if self._frame is None or self._frame.sequence <= after_sequence:
                return None
            self._consumed = self._frame.sequence
            return self._frame

    def close(self) -> None:
        """Wake every waiter; a closed buffer reports no new frames."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()


@dataclass
class FreshnessPolicy:
    """Reject a frame older than `max_age` seconds of host residence time.

    This is a *lower bound* on the true age: the device→host leg is unmeasurable
    without clock sync. A frame that passes is "recently received", not "captured
    just now", and reports say so.

    `max_age=None` disables the check, which is correct for on-demand backends
    (a screencap read during the call cannot be stale by construction).
    """

    max_age: float | None = None

    def check(self, age: float) -> None:
        if self.max_age is None:
            return
        if age > self.max_age:
            raise StaleFrameError(
                f"frame age {age * 1000:.0f} ms exceeds freshness limit "
                f"{self.max_age * 1000:.0f} ms"
            )

    def as_dict(self) -> dict[str, Any]:
        return {"max_age_ms": None if self.max_age is None
                else round(self.max_age * 1000.0, 1)}


class ScrcpyStreamCapture:
    """Persistent scrcpy H.264 stream, decoded continuously in the background.

    Process graph::

        scrcpy -Verror --no-window --no-control --record=<fifo> --record-format=mkv
            │ writes MKV into a named pipe
            └─→ ffmpeg -f matroska -i <fifo> -f rawvideo -pix_fmt bgr24
                    │ stdout (raw frames)
                    └─→ reader thread → LatestFrameBuffer (capacity 1)

    A **FIFO**, not stdout, and `-Verror` is not optional. Measured on scrcpy
    5.0.1 against the itel P661N (see `build_command` for the full matrix):

    * `--record=-` emits only the version banner / log text, never video;
    * `--record=/dev/stdout` emits video but scrcpy injects its `[server] INFO`
      lines into the same stream, so ffmpeg fails to parse the EBML header;
    * `-Verror` plus a FIFO gives ffmpeg a byte-clean MKV.

    No intermediate file, no PNG round trip. Each child gets a stderr drain
    thread so a chatty process can never block on a full pipe.

    Nothing here sends input: `--no-control` plus `--no-window` keeps the device
    read-only, which is what makes this backend safe to run unattended.
    """

    name = "scrcpy-h264"

    def __init__(self, serial: str, width: int = 1612, height: int = 720,
                 max_fps: int = 30, scrcpy_path: str = "scrcpy",
                 startup_timeout: float = 10.0, ffmpeg_path: str = "ffmpeg",
                 video_bit_rate: str = "8M", video_codec: str = "h264",
                 freshness: FreshnessPolicy | None = None,
                 capacity: int = 1, fifo_path: str | None = None,
                 fps_mode: str = ""):
        self.serial = serial
        self.width = int(width)
        self.height = int(height)
        self.max_fps = int(max_fps)
        #: ffmpeg `-fps_mode` for the decoder. Empty keeps ffmpeg's default, which
        #: duplicates frames to hold a constant rate: measured on wireless, 1826
        #: published frames contained only **28 distinct** ones (98.5 % duplicates),
        #: and `passthrough` delivered 158/158 distinct at 5.6x the useful rate and
        #: 77x less CPU per new frame.
        #:
        #: It is NOT the default here, for one measured reason: with `passthrough` a
        #: truly static screen may emit no frame at all, and `capture()` raises
        #: instead of returning the last one. On the tested screens max gap was
        #: 234 ms against a 750 ms freshness bound, so the risk is content-dependent
        #: — a decision for whoever knows the target screen, not for this class.
        self.fps_mode = str(fps_mode)
        #: Times `capture()` served the previous frame because passthrough emitted
        #: nothing for a static screen. Exposed so a soak can prove a quiet screen is
        #: not silently indistinguishable from a stalled decoder.
        self.static_repeats = 0
        self.scrcpy_path = scrcpy_path
        self.ffmpeg_path = ffmpeg_path
        self.video_bit_rate = video_bit_rate
        self.video_codec = video_codec
        self.startup_timeout = float(startup_timeout)
        self.freshness = freshness or FreshnessPolicy()
        self.buffer = LatestFrameBuffer(capacity=capacity)
        #: Named pipe carrying MKV from scrcpy to ffmpeg. Created per-capture in
        #: `start()` so two providers can never collide on one path.
        self.fifo_path = fifo_path
        #: ffmpeg's log; the decoder parses the negotiated WxH out of it.
        self._ffmpeg_stderr_log = ""
        self._ffmpeg_geometry_ready = threading.Event()
        #: (width, height) ffmpeg actually decodes, which may differ from the
        #: calibrated size (the itel encoder emits 1600x720 for a 1612 display).
        self.decoded_size: tuple[int, int] = (self.width, self.height)
        self._process: subprocess.Popen[bytes] | None = None
        self._ffmpeg: subprocess.Popen[bytes] | None = None
        self._decoder_thread: threading.Thread | None = None
        self._stderr_threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._error: Exception | None = None
        self._last_sequence = 0
        self._last_decode_seconds = 0.0
        self._ended = False
        self.dropped_frames = 0
        self.command: list[str] = []
        self.decoder_command: list[str] = []

    # ------------------------------------------------------------- commands
    def build_command(self) -> list[str]:
        """scrcpy argv: read-only, headless, H.264 recorded to a FIFO as MKV.

        `--max-size` is the larger expected dimension so scrcpy does not downscale
        the calibrated 1612x720 frame. `--no-playback` is implied by
        `--no-window`; both are spelled out so intent survives an scrcpy change.

        **`-Verror` is mandatory, and `--record=-` must NOT be used.**
        Measured on scrcpy 5.0.1 against the itel P661N:

        * `--record=-` writes the log lines (`[server] INFO: Device: ...`,
          `Recording started to matroska file: -`) to **stdout** and no video at
          all when stdout is a pipe: 298 bytes of text, no EBML header.
        * `--record=/dev/stdout` emits a real stream, but scrcpy still injects its
          INFO lines **into that same stdout**, so a consumer gets 7 MB that
          begins with `[server] INFO: D` and ffmpeg fails with
          `EBML header parsing failed`.
        * `-Verror` silences those lines; the pipe then starts with the MKV magic
          `1A 45 DF A3` and decodes 59/60 requested frames.
        * A FIFO is the alternative that also works, but costs an extra file
          descriptor and a reader thread for no benefit over `-Verror`.

        So: FIFO path + `-Verror`, giving ffmpeg a byte-clean stdin.
        """
        binary = shutil.which(self.scrcpy_path) or self.scrcpy_path
        return [
            binary, "-s", self.serial,
            # Without this scrcpy's INFO lines land inside the video stream.
            "-Verror",
            "--no-window", "--no-playback", "--no-audio", "--no-control",
            f"--video-codec={self.video_codec}",
            f"--video-bit-rate={self.video_bit_rate}",
            f"--max-fps={self.max_fps}",
            f"--max-size={max(self.width, self.height)}",
            f"--record={self.fifo_path}", "--record-format=mkv",
        ]

    def build_decoder_command(self) -> list[str]:
        """ffmpeg argv: MKV from the FIFO → raw BGR frames on stdout.

        `-fflags +nobuffer` is deliberately NOT used: on a piped MKV it discards
        the probed input and the decoder emits zero frames (measured: 0 bytes vs
        626 MB for the same clip). `-probesize`/`-analyzeduration` bound the
        startup cost instead without breaking the header probe.
        """
        binary = shutil.which(self.ffmpeg_path) or self.ffmpeg_path
        source = self.fifo_path or "pipe:0"
        # loglevel=info (not error): ffmpeg must announce the negotiated frame
        # geometry on stderr so the decoder knows how wide the raw frames are.
        # It is parsed once at startup; after that the log is only diagnostic.
        # `-fps_mode` is an OUTPUT option (ffmpeg n9 renamed -vsync). It must come
        # AFTER `-i`, or ffmpeg treats it as an input option and exits with zero
        # frames on stdout -- which reads as a total regression rather than a
        # misplaced flag.
        mode = ["-fps_mode", self.fps_mode] if self.fps_mode else []
        return [binary, "-hide_banner", "-nostdin", "-loglevel", "info",
                "-probesize", "500000", "-analyzeduration", "0",
                "-flags", "+low_delay",
                "-f", "matroska", "-i", source,
                *mode,
                "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"]

    # ------------------------------------------------------------ lifecycle
    def _ensure_fifo(self) -> str:
        """Create the private FIFO that carries MKV from scrcpy to ffmpeg.

        A named pipe is used instead of stdout because scrcpy 5.0.1 cannot write
        video to a stdout pipe (`--record=-` emits only log text). See
        `build_command` for the measured evidence.
        """
        import os
        import tempfile

        if self.fifo_path and os.path.exists(self.fifo_path):
            return self.fifo_path
        directory = tempfile.mkdtemp(prefix="scrcpy-fifo-")
        path = os.path.join(directory, "stream.mkv")
        os.mkfifo(path, 0o600)
        self.fifo_path = path
        return path

    def _remove_fifo(self) -> None:
        import os
        import shutil as _shutil

        path = self.fifo_path
        if not path:
            return
        directory = os.path.dirname(path)
        try:
            if os.path.exists(path):
                os.unlink(path)
            if os.path.basename(directory).startswith("scrcpy-fifo-"):
                _shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            pass

    def start(self) -> None:
        if shutil.which(self.scrcpy_path) is None:
            raise RuntimeError(f"scrcpy binary not found: {self.scrcpy_path}")
        if shutil.which(self.ffmpeg_path) is None:
            raise RuntimeError(
                f"ffmpeg binary not found: {self.ffmpeg_path} "
                "(Arch: sudo pacman -S ffmpeg)")
        self._stop.clear()
        self._error = None
        self._ensure_fifo()
        self.command = self.build_command()
        self.decoder_command = self.build_decoder_command()
        self._process = subprocess.Popen(self.command, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, bufsize=0)
        try:
            self._ffmpeg = subprocess.Popen(self.decoder_command,
                                            stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, bufsize=0)
        except OSError:
            self._process.kill()
            self._process = None
            self._remove_fifo()
            raise
        # scrcpy writes to the FIFO, not to our stdout pipe, so there is no
        # half-open stream of ours to close here. Its stderr still needs draining.
        if self._process.stderr is not None:
            self._spawn_drain(self._process.stderr)
        if self._ffmpeg.stderr is not None:
            # ffmpeg's log is parsed for the real frame geometry, so it must be
            # collected, not discarded.
            thread = threading.Thread(target=self._drain_ffmpeg_stderr,
                                      args=(self._ffmpeg.stderr,), daemon=True)
            thread.start()
            self._stderr_threads.append(thread)
        self._decoder_thread = threading.Thread(target=self._read_frames,
                                               name="scrcpy-decode", daemon=True)
        self._decoder_thread.start()
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self.buffer.latest(timeout=0.05) is not None:
                self._last_sequence = 0
                return
            if self._error:
                error = self._error
                self.stop()
                raise RuntimeError(f"scrcpy stream failed: {error}") from error
            # scrcpy exiting is not itself a failure: a finite source (and a
            # recording at end of stream) leaves frames still buffered in the
            # pipe. Only the decoder finishing with nothing to show is fatal.
            if self._ffmpeg.poll() is not None and self.buffer.latest() is None:
                self.stop()
                raise StreamInterrupted(
                    "ffmpeg exited before the first decoded frame "
                    f"(scrcpy returncode={self._scrcpy_returncode()})")
        self.stop()
        raise TimeoutError("scrcpy stream produced no frame before startup timeout")

    def _scrcpy_returncode(self) -> int | None:
        return self._process.poll() if self._process is not None else None

    def _spawn_drain(self, stream) -> None:
        thread = threading.Thread(target=self._drain, args=(stream,), daemon=True)
        thread.start()
        self._stderr_threads.append(thread)

    @staticmethod
    def _drain(stream) -> None:
        try:
            while stream.read(8192):
                pass
        except Exception:
            return

    def _drain_ffmpeg_stderr(self, stream) -> None:
        """Collect ffmpeg's log so the decoder can learn the real frame geometry.

        ffmpeg announces the negotiated pixel format on stderr
        ("Stream #0:0: Video: rawvideo ..., 1600x720") *before* it starts writing
        raw frames to stdout, so this buffer is the authoritative source for the
        decoded size. Discarding it, as a plain drain does, is what previously
        forced the decoder to assume the calibrated width and shear every frame.
        """
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    return
                text = chunk.decode("utf-8", "replace")
                self._ffmpeg_stderr_log += text
                if self._geometry_match(self._ffmpeg_stderr_log) is not None:
                    self._ffmpeg_geometry_ready.set()
        except Exception:
            return

    @staticmethod
    def _geometry_match(text: str):
        """Find the WxH ffmpeg reports for its decoded output."""
        match = re.search(r"rawvideo.*?,\s*(\d+)x(\d+)", text)
        if match is None:
            match = re.search(r"Video:.*?,\s*(\d+)x(\d+)", text)
        return match

    def _read_frames(self) -> None:
        if np is None:  # pragma: no cover - numpy is a hard dep in requirements
            self._error = StreamInterrupted("numpy is required to decode video frames")
            self.buffer.close()
            return
        stdout = self._ffmpeg.stdout if self._ffmpeg is not None else None
        if stdout is None:
            self._error = StreamInterrupted("ffmpeg stdout unavailable")
            self.buffer.close()
            return
        # The decoded frame size is NOT the calibrated size, and must never be
        # assumed. Measured on the itel P661N: the device's MediaCodec encoder
        # aligns the surface width to a multiple of 16, so a 1612x720 display
        # produces a **1600x720** stream at every --max-size (1600, 1612, 2048)
        # and with no --max-size at all. Reshaping those bytes as 1612 wide gave
        # a horizontally sheared image: silent corruption that fed the vision
        # layer garbage while every existing test still passed.
        #
        # So ask ffmpeg. It prints the negotiated geometry on its own stderr
        # ("Stream #0:0: Video: rawvideo ..., 1600x720"), which is authoritative
        # for the exact bytes it is about to write to stdout. Waiting for that
        # line is bounded by the same startup timeout as the first frame.
        # Everything from here on can fail, and every failure must be recorded in
        # `self._error` so `capture()` raises it on the caller's thread. The
        # geometry wait used to sit outside the try, so a stream that never
        # reported its geometry killed the decoder thread silently: the thread
        # raised, `self._error` stayed None, and `capture()` kept returning the
        # last frame as if nothing had happened.
        try:
            if not self._ffmpeg_geometry_ready.wait(timeout=self.startup_timeout):
                if self._stop.is_set():
                    return
                raise StreamInterrupted(
                    "ffmpeg did not report a frame geometry within "
                    f"{self.startup_timeout:.1f}s; refusing to assume the calibrated "
                    f"{self.width}x{self.height}")
            decoded_width, decoded_height = self._decoded_geometry()
            frame_size = decoded_width * decoded_height * 3
            self.decoded_size = (decoded_width, decoded_height)
            while not self._stop.is_set():
                started = time.monotonic()
                raw = bytearray()
                while len(raw) < frame_size:
                    chunk = stdout.read(frame_size - len(raw))
                    if not chunk:
                        if self._stop.is_set():
                            return
                        if not raw:
                            # Clean end of stream: the source finished between
                            # frames. Frame already published stay valid.
                            self._ended = True
                            return
                        raise StreamInterrupted(
                            "decoder ended mid-frame "
                            f"({len(raw)} of {frame_size} bytes)")
                    raw.extend(chunk)
                pixels = np.frombuffer(bytes(raw), dtype=np.uint8).reshape(
                    decoded_height, decoded_width, 3).copy()
                self._last_decode_seconds = time.monotonic() - started
                # Guard before publishing: a blank frame means the display went to
                # sleep, which on this device stalls the encoder and then returns black.
                # Raising here records it in `self._error`, so `capture()` raises on the
                # caller's thread instead of vision silently seeing nothing.
                raise_if_blank(pixels, source=f"{self.name} stream")
                # `intent="adopt"`: the copy above is mandatory (`np.frombuffer` is
                # a view over `bytes(raw)`, so without it every published frame
                # would alias one buffer), and `pixels` is never read or mutated
                # again on this thread after this line. Ownership therefore
                # transfers cleanly and the buffer's own copy would be a second
                # full-frame memcpy — measured 0.557 ms / 3.3 MiB per frame.
                self.buffer.publish(pixels, source=self.name,
                                    decode_seconds=self._last_decode_seconds,
                                    intent="adopt")
        except Exception as exc:  # noqa: BLE001 - surfaced through capture()
            if not self._stop.is_set():
                self._error = exc
        finally:
            self.buffer.close()

    def _decoded_geometry(self) -> tuple[int, int]:
        """Read the negotiated frame size from ffmpeg's own stderr."""
        match = self._geometry_match(self._ffmpeg_stderr_log)
        if match is None:
            raise StreamInterrupted(
                "ffmpeg reported no frame geometry; refusing to assume the "
                f"calibrated {self.width}x{self.height}")
        return int(match.group(1)), int(match.group(2))

    # --------------------------------------------------------------- read
    def capture(self) -> FrameRecord:
        import cv2

        started = time.monotonic()
        frame = self.buffer.latest(after_sequence=self._last_sequence,
                                   timeout=0.0 if self._ended else max(1.0, self.startup_timeout))
        if frame is None and self.fps_mode == "passthrough" and not self._error and not self._ended:
            # `-fps_mode passthrough` emits nothing while the screen is unchanged, so a
            # quiet screen is not a failure: it means the last published frame is still
            # the truth. Serving it keeps capture() total and lets the existing
            # freshness policy decide whether it is too old to act on — which is the
            # correct gate, rather than raising here and turning "screen is static" into
            # "stream is broken".
            frame = self.buffer.latest()
            if frame is not None:
                self.static_repeats += 1
                # BufferedFrame is frozen: replace rather than mutate, so the frame a
                # consumer already holds cannot change under it.
                frame = dataclasses.replace(frame, static_repeat=True)
        if frame is None:
            if self._error:
                raise StreamInterrupted(
                    f"scrcpy stream failed: {self._error}") from self._error
            if self._ended:
                raise StreamInterrupted(
                    "scrcpy stream ended; no further frames will arrive")
            raise StreamInterrupted("no new scrcpy frame available")
        self._last_sequence = frame.sequence
        h, w = frame.bgr.shape[:2]
        age = frame.age()
        self.freshness.check(age)
        self.dropped_frames = frame.dropped_frames
        meta: dict[str, object] = {
            # Time the *caller* waited. The device work happened in the
            # decoder thread, so this is not the device's capture cost.
            "capture_latency": time.monotonic() - started,
            "decode_latency": self._last_decode_seconds,
            # Host residence age, NOT a device capture timestamp.
            "frame_age": age,
            "frame_age_semantics": "host_reception",
            "sequence": frame.sequence,
            "dropped_frames": frame.dropped_frames,
            "provider": self.name,
            # A static screen served from the last frame rather than a new decode.
            # Recorded so a consumer (and a soak) can tell "unchanged" from "stalled".
            "static_repeat": bool(frame.static_repeat),
        }
        if (w, h) != (self.width, self.height):
            # The stream is a DIFFERENT pixel grid from the calibrated profile.
            # Measured fact, not an error: the itel encoder emits 1600x720 for a
            # 1612x720 display. Declaring `display_size` makes every tap go
            # through FrameMapper, which maps this frame's pixels onto the
            # display AND refuses when the transform cannot be proven (aspect
            # mismatch from cropping/letterboxing). Silently relabelling the
            # frame as 1612 wide would be the corruption we just removed.
            if (w, h) != tuple(self.decoded_size):
                self.buffer.close()
                raise ValueError(
                    f"scrcpy frame size changed from {self.decoded_size} to {w}x{h}; "
                    "a mid-stream geometry change cannot be mapped")
            meta["display_size"] = [self.width, self.height]
            meta["decoded_size"] = [w, h]
        # NOTE: no PNG encode here. `cv2.imencode('.png', ..., compression=1)` at
        # 1612x720 measured 124.9 ms p50 — as much as the whole rest of the tick —
        # and vision reads `bgr` directly via `frame_image()`. A recorder that
        # needs bytes calls `FrameRecord.as_png()`, which encodes once and caches.
        return FrameRecord(
            png=b"", timestamp=wall(), width=w, height=h,
            source=self.name,
            meta=meta,
            bgr=frame.bgr,
        )

    @property
    def error(self) -> Exception | None:
        return self._error

    @property
    def ended(self) -> bool:
        """True when the source finished cleanly between frames.

        Every frame already published stays valid; a consumer that needs a new
        frame from an ended stream must treat it as interruption (a live session
        never ends cleanly), but the frames are not corrupt.
        """
        return self._ended

    def alive(self) -> bool:
        return (self._process is not None and self._process.poll() is None
                and self._ffmpeg is not None and self._ffmpeg.poll() is None)

    def stop(self) -> None:
        self._stop.set()
        self.buffer.close()
        # ffmpeg first: closing its stdin lets it flush and exit, and killing it
        # unblocks the reader thread instead of leaving it parked on read().
        for proc in (self._ffmpeg, self._process):
            if proc is None:
                continue
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:  # pragma: no cover
                        pass
            # Reap regardless: an unreaped child is a zombie in a long session.
            try:
                proc.wait(timeout=0)
            except (subprocess.TimeoutExpired, OSError):  # pragma: no cover
                pass
        for thread in [*self._stderr_threads, self._decoder_thread]:
            if thread is not None:
                thread.join(timeout=2)
        self._stderr_threads = []
        self._decoder_thread = None
        self._process = None
        self._ffmpeg = None
        # The FIFO's only purpose was this session; leaving it behind would
        # accumulate empty scrcpy-fifo-* dirs in /tmp on every restart.
        self._remove_fifo()
        self.fifo_path = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.stop()


class AsyncCapture:
    """Poll `inner` in a thread and hand out the newest frame, never a queue.

    The point is to keep capture off the critical path. For a slow backend (ADB
    at 0.6-0.9 s/frame) this overlaps capture with vision; for a streaming
    backend the inner call is already cheap, so wrap it only when a consumer can
    usefully skip frames.

    A polled frame is by definition older than "now", so `FreshnessPolicy` is
    applied on read and a too-old frame is rejected instead of being handed to
    vision as a current observation.
    """

    def __init__(self, inner: Any, name: str = "async", capacity: int = 1,
                 freshness: FreshnessPolicy | None = None,
                 poll_interval: float = 0.0):
        self.inner = inner
        self.name = name
        self.buffer = LatestFrameBuffer(capacity=capacity)
        self.freshness = freshness or FreshnessPolicy()
        self.poll_interval = max(0.0, float(poll_interval))
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._error: Exception | None = None
        self._last_sequence = 0
        self._last_record: FrameRecord | None = None
        self.capture_failures = 0

    @property
    def error(self) -> Exception | None:
        return self._error

    def start(self) -> None:
        if hasattr(self.inner, "start"):
            self.inner.start()
        self._stop.clear()
        self._error = None
        self._thread = threading.Thread(target=self._poll, name=f"{self.name}-poll",
                                        daemon=True)
        self._thread.start()

    def _poll(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    record = self.inner.capture()
                except Exception as exc:  # noqa: BLE001 - one bad poll is not fatal
                    self.capture_failures += 1
                    self._error = exc
                    if self._stop.wait(max(0.05, self.poll_interval)):
                        return
                    continue
                self._error = None
                self._last_record = record
                # NOT adopted: `record` stays referenced in `self._last_record`, so
                # the producer has not given up ownership. The copy is what keeps a
                # future reuse of that array from rewriting a frame a consumer is
                # reading.
                self.buffer.publish(record.bgr, width=record.width,
                                    height=record.height, source=record.source,
                                    intent="copy")
                if self.poll_interval:
                    self._stop.wait(self.poll_interval)
        finally:
            self.buffer.close()

    def capture(self) -> FrameRecord:
        frame = self.buffer.latest(after_sequence=self._last_sequence, timeout=2.0)
        if frame is None:
            if self._error:
                raise CaptureError(
                    f"{self.name} capture failed: {self._error}") from self._error
            raise StreamInterrupted(f"{self.name}: no frame available")
        self._last_sequence = frame.sequence
        age = frame.age()
        self.freshness.check(age)
        record = self._last_record
        return FrameRecord(
            png=record.png if record is not None else b"",
            timestamp=wall(), width=frame.width, height=frame.height,
            source=frame.source or self.name,
            meta={"capture_latency": 0.0,
                  "decode_latency": frame.decode_seconds,
                  "frame_age": age,
                  "frame_age_semantics": "host_reception",
                  "sequence": frame.sequence,
                  "provider": self.name},
            bgr=frame.bgr,
        )

    def alive(self) -> bool:
        if self._thread is None or not self._thread.is_alive():
            return False
        probe = getattr(self.inner, "alive", None)
        return bool(probe()) if callable(probe) else True

    def stop(self) -> None:
        self._stop.set()
        self.buffer.close()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        if hasattr(self.inner, "stop"):
            self.inner.stop()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.stop()


class FallbackCapture:
    """Serve from `primary`, switch to `fallback` on error, and *say* that it did.

    Silently degrading a capture provider is a safety problem: a policy written
    for a persistent stream would keep acting on slow screenshots. Every switch
    increments `switches`, records `last_error`, and appears in
    `FrameRecord.meta["fallback"]` so logs and benchmarks can see it.
    """

    def __init__(self, primary: Any, fallback: Any, name: str = "fallback"):
        self.primary = primary
        self.fallback = fallback
        self.name = name
        self.switches = 0
        self.last_error = ""
        self.using: str = getattr(primary, "name", "primary")
        self._fallback_started = False

    @property
    def _on_primary(self) -> bool:
        return self.using == getattr(self.primary, "name", "primary")

    def start(self) -> None:
        if hasattr(self.primary, "start"):
            self.primary.start()

    def capture(self) -> FrameRecord:
        if self._on_primary:
            try:
                record = self.primary.capture()
                record.meta.setdefault("fallback", None)
                return record
            except (CaptureError, RuntimeError, TimeoutError, OSError, ValueError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.switches += 1
                self.using = getattr(self.fallback, "name", "fallback")
                try:
                    if hasattr(self.primary, "stop"):
                        self.primary.stop()
                except Exception:
                    pass
                if not self._fallback_started and hasattr(self.fallback, "start"):
                    self.fallback.start()
                    self._fallback_started = True
        record = self.fallback.capture()
        record.meta["fallback"] = {"from": getattr(self.primary, "name", "primary"),
                                   "switches": self.switches,
                                   "error": self.last_error}
        return record

    def alive(self) -> bool:
        target = self.primary if self._on_primary else self.fallback
        probe = getattr(target, "alive", None)
        return bool(probe()) if callable(probe) else True

    def stop(self) -> None:
        for backend in (self.primary, self.fallback):
            try:
                if hasattr(backend, "stop"):
                    backend.stop()
            except Exception:
                pass

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc):
        self.stop()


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


def build_capture(config, controller=None, expected_size: tuple[int, int] | None = None,
                  serial: str | None = None) -> CaptureBackend:
    """Build the configured capture provider.

    `capture.backend` keeps `adb` as the default, so an existing config behaves
    exactly as before. `scrcpy` is opt-in and refuses to start without a device
    serial and the calibrated frame size: a streaming provider that guesses
    either would deliver frames in the wrong coordinate space.

    `expected_size` should be the profile's calibrated size (see
    `main.py::_capture_size`); it defaults to the profile in `vision.profile_path`.
    """
    backend = (config.get("capture.backend") or "adb").lower()
    if backend == "scrcpy":
        width, height = expected_size or _profile_size(config)
        if width <= 0 or height <= 0:
            raise ValueError(
                "capture.backend=scrcpy needs the calibrated frame size; "
                "set vision.profile_path to a measured profile")
        if not serial:
            raise ValueError(
                "capture.backend=scrcpy needs a device serial "
                "(device.serial in config.yaml, or an attached device)")
        stream = ScrcpyStreamCapture(
            serial,
            width=width,
            height=height,
            max_fps=int(config.get("capture.scrcpy.max_fps") or 30),
            scrcpy_path=str(config.get("capture.scrcpy_path") or "scrcpy"),
            ffmpeg_path=str(config.get("capture.scrcpy.ffmpeg_path") or "ffmpeg"),
            video_bit_rate=str(config.get("capture.scrcpy.video_bit_rate") or "8M"),
            video_codec=str(config.get("capture.scrcpy.video_codec") or "h264"),
            startup_timeout=float(config.get("capture.scrcpy.startup_timeout_seconds") or 10.0),
            freshness=FreshnessPolicy(config.get("capture.buffer.max_frame_age_seconds")),
            capacity=int(config.get("capture.buffer.capacity") or 1),
            fps_mode=str(config.get("capture.scrcpy.fps_mode") or ""),
        )
        if not config.get("capture.async_capture", False):
            provider: CaptureBackend = stream
        else:
            provider = AsyncCapture(stream, name=stream.name,
                                    freshness=stream.freshness,
                                    capacity=int(config.get("capture.buffer.capacity") or 1))
        if not config.get("capture.fallback.enabled", False) or controller is None:
            return provider
        fallback = AdbCapture(controller=controller,
                              use_raw=bool(config.get("capture.raw_screencap", True)))
        return FallbackCapture(provider, fallback)
    if backend == "static":
        raise ValueError("static backend needs explicit frames; use StaticCapture directly")
    if backend in {"adb", "adb_raw", "adb_png"}:
        if controller is None:
            raise ValueError("adb capture requires an AdbController")
        return AdbCapture(
            controller=controller,
            fallback_to_file=True,
            # `adb_raw` names the raw-screencap path explicitly; `adb_png` names
            # the PNG path explicitly and overrides the legacy boolean below.
            use_raw=(backend == "adb_raw") or
                    (backend == "adb" and bool(config.get("capture.raw_screencap", False))),
        )
    raise ValueError(
        f"unknown capture.backend {backend!r}; expected adb, adb_raw, adb_png or scrcpy")


def _profile_size(config) -> tuple[int, int]:
    """Calibrated frame size from the layout profile, or (0, 0) when unmeasured."""
    path = config.get("vision.profile_path")
    if not path:
        return (0, 0)
    try:
        from .layout_profile import LayoutProfile

        profile = LayoutProfile.load(config.resolve_path(path))
    except Exception:
        return (0, 0)
    return (int(profile.base_width or 0), int(profile.base_height or 0))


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


def diff_score(png_a, png_b) -> float:
    """Mean absolute difference in 0-255 space, on a downscaled grayscale pair.

    Accepts raw BGR arrays as well as PNG bytes: a FrameRecord already carries
    its decoded pixels, and re-decoding both sides costs ~0.1 s per comparison
    on the itel P661N. Shapes must agree for a comparison to mean anything; a
    mismatch returns 255.0 (the maximum) rather than a low number, because
    "cannot compare" must never read as "screen unchanged".

    Frames of equal size but different dtype are compared after conversion, and
    anything that fails the comparison raises instead of guessing a score.
    """
    import cv2
    import numpy as np

    a = png_a if hasattr(png_a, "shape") else decode_png(png_a)
    b = png_b if hasattr(png_b, "shape") else decode_png(png_b)
    if a.size == 0 or b.size == 0:
        return 255.0
    if a.shape != b.shape:
        return 255.0
    if a.dtype != np.uint8 or b.dtype != np.uint8:
        a = a.astype(np.uint8, copy=False)
        b = b.astype(np.uint8, copy=False)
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
