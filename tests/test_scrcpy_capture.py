"""Capture providers: bounded latest-frame delivery, freshness, fallback, decode.

The scrcpy provider is the only backend whose frames come from a child process,
so it gets both mocked lifecycle tests (fast, deterministic) and end-to-end tests
that pipe a real H.264/MKV stream through the real ffmpeg. The end-to-end tests
are what prove the process chain and the pixel contract; the mocks prove the
failure paths, which cannot be triggered reliably with a real device attached.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time

import numpy as np
import pytest

from core.screen_capture import (
    AdbCapture,
    AsyncCapture,
    CaptureError,
    FallbackCapture,
    FreshnessPolicy,
    LatestFrameBuffer,
    ScrcpyStreamCapture,
    StaleFrameError,
    StreamInterrupted,
    build_capture,
    frame_image,
)
from core.types import FrameRecord

W, H = 1612, 720


# --------------------------------------------------------------------- buffer
def test_latest_frame_buffer_drops_stale_frames():
    buffer = LatestFrameBuffer()
    buffer.publish(np.zeros((H, W, 3), dtype=np.uint8), captured_at=1.0)
    buffer.publish(np.ones((H, W, 3), dtype=np.uint8), captured_at=2.0)

    frame = buffer.latest()

    assert frame is not None
    assert frame.captured_at == 2.0
    assert frame.dropped_frames == 1
    assert frame.bgr[0, 0, 0] == 1


def test_published_pixels_are_copied_so_producers_cannot_mutate_a_consumed_frame():
    """A decoder reusing its scratch buffer must not rewrite frames in flight."""
    buffer = LatestFrameBuffer()
    scratch = np.zeros((4, 4, 3), dtype=np.uint8)
    scratch[:, :, 0] = 10
    buffer.publish(scratch)
    scratch[:, :, 0] = 200  # producer reuses its array for the next frame

    frame = buffer.latest()

    assert frame is not None
    assert int(frame.bgr.max()) == 10, "consumer must see the published pixels"


def test_latest_buffer_waits_for_new_sequence_without_reusing_stale_frame():
    buffer = LatestFrameBuffer()
    buffer.publish(np.zeros((1, 1, 3), dtype=np.uint8))
    prior = buffer.latest()
    assert prior is not None
    assert buffer.latest(after_sequence=prior.sequence, timeout=0.001) is None


def test_sequence_numbers_strictly_increase_and_frames_carry_geometry():
    buffer = LatestFrameBuffer()
    seen = []
    for _ in range(3):
        buffer.publish(np.zeros((H, W, 3), dtype=np.uint8), source="test")
        seen.append(buffer.latest().sequence)
    assert seen == sorted(set(seen)) and len(set(seen)) == 3
    last = buffer.latest()
    assert (last.width, last.height) == (W, H)
    assert last.source == "test"


def test_close_wakes_a_blocked_consumer_instead_of_hanging_shutdown():
    """A stopped producer must not leave the vision consumer parked forever."""
    buffer = LatestFrameBuffer()
    result: list[object] = []

    def wait() -> None:
        result.append(buffer.latest(after_sequence=0, timeout=5.0))

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    time.sleep(0.05)
    buffer.close()
    thread.join(timeout=1.0)

    assert not thread.is_alive(), "close() must unblock a waiting consumer"
    assert result == [None]


def test_buffer_keeps_only_the_newest_frame_of_a_burst():
    """Capacity is bounded: publishing N frames must never queue N frames."""
    buffer = LatestFrameBuffer()
    for _ in range(50):
        buffer.publish(np.zeros((2, 2, 3), dtype=np.uint8))
    assert buffer.sequence == 50
    frame = buffer.latest()
    assert frame.sequence == 50, "the newest frame wins; the other 49 were dropped"
    assert frame.dropped_frames == 49


# ------------------------------------------------------------------ freshness
def test_freshness_policy_rejects_a_frame_older_than_the_limit():
    policy = FreshnessPolicy(max_age=0.25)
    policy.check(0.10)
    with pytest.raises(StaleFrameError, match="freshness limit"):
        policy.check(0.30)


def test_freshness_policy_disabled_reports_none_not_zero():
    assert FreshnessPolicy().as_dict() == {"max_age_ms": None}
    FreshnessPolicy().check(99.0)  # disabled: no rejection, no fabricated age
    with pytest.raises(StaleFrameError):
        FreshnessPolicy(max_age=0.75).check(9.0)


def test_stream_capture_refuses_a_stale_frame():
    class StaleProvider(ScrcpyStreamCapture):
        def __init__(self):
            super().__init__("unused", freshness=FreshnessPolicy(max_age=0.05))
            self.buffer.publish(np.zeros((H, W, 3), dtype=np.uint8),
                                captured_at=time.monotonic() - 5.0)

    with pytest.raises(StaleFrameError):
        StaleProvider().capture()


# -------------------------------------------------------------------- scrcpy
def _patch_binaries(monkeypatch):
    monkeypatch.setattr("core.screen_capture.shutil.which", lambda name: f"/usr/bin/{name}")


class _FakeProcess:
    """Minimal Popen stand-in: no pipes, never exits, records nothing."""

    def __init__(self, *args, **kwargs):
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self.returncode = None

    def poll(self):
        return None

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def test_scrcpy_command_is_read_only_headless_and_uses_a_stdout_pipe(monkeypatch):
    launched: list[list[str]] = []
    _patch_binaries(monkeypatch)
    monkeypatch.setattr("core.screen_capture.subprocess.Popen",
                        lambda command, **kw: launched.append(command) or _FakeProcess())

    provider = ScrcpyStreamCapture("device", width=W, height=H, max_fps=30)
    monkeypatch.setattr(provider, "_read_frames", lambda: None)
    monkeypatch.setattr(provider, "_spawn_drain", lambda _stream: None)
    monkeypatch.setattr(provider.buffer, "latest",
                        lambda after_sequence=0, timeout=0.0: object())

    provider.start()

    scrcpy_cmd, ffmpeg_cmd = launched
    assert "--no-control" in scrcpy_cmd, "read-only: this backend must never send input"
    assert "--no-window" in scrcpy_cmd
    assert "--max-size=1612" in scrcpy_cmd, "must not downscale the calibrated frame"
    assert "--max-fps=30" in scrcpy_cmd
    # --- measured on scrcpy 5.0.1 + itel P661N (see build_command docstring) ---
    assert "-Verror" in scrcpy_cmd, (
        "without -Verror scrcpy writes '[server] INFO: ...' into the video "
        "stream; ffmpeg then fails with 'EBML header parsing failed'")
    assert not any(arg == "--record=-" or arg == "--record=/dev/stdout"
                   for arg in scrcpy_cmd), (
        "--record=- yields only log text on a stdout pipe; /dev/stdout mixes "
        "logs into the video. A FIFO is the target that works")
    assert any(arg.startswith("--record=") and "scrcpy-fifo" in arg
               for arg in scrcpy_cmd), "scrcpy must write MKV into our FIFO"
    assert "--record-format=mkv" in scrcpy_cmd
    assert not any(arg.startswith("--v4l2") for arg in scrcpy_cmd), (
        "v4l2loopback is not installed here; /dev/video0 is the webcam")
    assert "rawvideo" in ffmpeg_cmd and "bgr24" in ffmpeg_cmd
    # ffmpeg reads the FIFO, not pipe:0 (scrcpy's stdout is unusable).
    assert ffmpeg_cmd[ffmpeg_cmd.index("-i") + 1].endswith("stream.mkv")
    assert "nobuffer" not in ffmpeg_cmd, (
        "-fflags +nobuffer drops the probed MKV input and yields zero frames")
    assert (provider.width, provider.height) == (W, H)


def test_scrcpy_start_fails_clearly_without_the_ffmpeg_decoder(monkeypatch):
    monkeypatch.setattr("core.screen_capture.shutil.which",
                        lambda name: None if name == "ffmpeg" else f"/usr/bin/{name}")
    with pytest.raises(RuntimeError, match="ffmpeg binary not found"):
        ScrcpyStreamCapture("device").start()


def test_scrcpy_capture_returns_frame_record_contract():
    class FakeProvider(ScrcpyStreamCapture):
        def __init__(self):
            super().__init__("unused")
            self.buffer.publish(np.zeros((H, W, 3), dtype=np.uint8),
                                captured_at=time.monotonic())

    record = FakeProvider().capture()

    assert record.width == W
    assert record.height == H
    assert record.source == "scrcpy-h264"
    assert record.bgr.shape == (H, W, 3)
    # No eager PNG encode: measured 124.9 ms p50 per frame. Vision reads `bgr`;
    # `as_png()` encodes once on demand for a recorder.
    assert record.png == b"", "streamed frames must not pay a 124 ms PNG encode"
    assert record.as_png().startswith(b"\x89PNG\r\n\x1a\n"), \
        "a recorder must still be able to get PNG bytes on demand"
    assert record.meta["frame_age_semantics"] == "host_reception"
    assert record.meta["provider"] == "scrcpy-h264"


def test_scrcpy_capture_rejects_a_mid_stream_geometry_change():
    """A frame that does not match the measured decode size cannot be mapped.

    The device legitimately decodes at 1600x720 for a 1612x720 display (the
    MediaCodec encoder aligns width to 16), so a 12-px difference from the
    calibrated size is NORMAL and must be mapped, not rejected. What is never
    acceptable is the geometry changing *again* mid-stream: the mapper would then
    have to rescale to a third grid with no calibration to justify it.
    """

    class ChangedFrameProvider(ScrcpyStreamCapture):
        def __init__(self):
            super().__init__("unused", width=W, height=H)
            self.decoded_size = (W - 12, H)
            # A THIRD geometry: neither the calibrated size nor the measured one.
            self.buffer.publish(np.zeros((H, W - 24, 3), dtype=np.uint8),
                                captured_at=time.monotonic())

    with pytest.raises(ValueError, match="geometry"):
        ChangedFrameProvider().capture()


def test_a_frame_that_differs_from_the_calibrated_size_declares_the_transform():
    """A 1600x720 frame for a 1612x720 display must be served WITH display_size.

    This is the measured real-device case. Without `display_size` the executor
    would treat frame pixels as display pixels and every tap would drift.
    """

    class NarrowProvider(ScrcpyStreamCapture):
        def __init__(self):
            super().__init__("unused", width=W, height=H)
            self.decoded_size = (W - 12, H)
            self.buffer.publish(np.zeros((H, W - 12, 3), dtype=np.uint8),
                                captured_at=time.monotonic())

    record = NarrowProvider().capture()

    assert record.meta["display_size"] == [W, H], \
        "frame-space pixels must be mapped onto the display, not assumed equal"
    assert record.meta["decoded_size"] == [W - 12, H]
    assert (record.width, record.height) == (W - 12, H), \
        "the record must describe the pixels it actually carries"


def test_scrcpy_capture_raises_stream_interrupted_when_the_reader_died():
    """A dead decoder must surface as a capture error, never as an empty frame."""
    provider = ScrcpyStreamCapture("unused")
    provider._error = StreamInterrupted("decoder ended mid-frame")

    with pytest.raises(StreamInterrupted, match="decoder ended mid-frame"):
        provider.capture()


def test_scrcpy_capture_reports_no_frame_instead_of_blocking_forever():
    provider = ScrcpyStreamCapture("unused", startup_timeout=0.05)
    provider.buffer.close()
    provider._error = StreamInterrupted("stream stopped")

    with pytest.raises(StreamInterrupted):
        provider.capture()


def test_scrcpy_stop_is_idempotent_and_leaves_no_live_children():
    provider = ScrcpyStreamCapture("unused")
    provider.stop()
    provider.stop()  # second call must not raise
    assert provider.alive() is False


# ------------------------------------------------------------------ fallback
class _BrokenProvider:
    name = "broken"

    def __init__(self):
        self.stopped = False

    def start(self):
        return None

    def capture(self):
        raise StreamInterrupted("scrcpy exited")

    def stop(self):
        self.stopped = True


class _WorkingProvider:
    name = "adb-raw"

    def __init__(self):
        self.started = False

    def start(self):
        self.started = True

    def capture(self):
        return FrameRecord(png=b"", timestamp=0.0, width=W, height=H, source="adb-raw")

    def stop(self):
        return None


def test_fallback_switches_once_and_reports_the_switch_on_every_frame():
    primary, backup = _BrokenProvider(), _WorkingProvider()
    capture = FallbackCapture(primary, backup)

    first = capture.capture()
    second = capture.capture()

    assert first.source == "adb-raw"
    assert first.meta["fallback"]["from"] == "broken"
    assert first.meta["fallback"]["switches"] == 1
    assert second.meta["fallback"]["switches"] == 1, "must not count the same switch twice"
    assert primary.stopped and backup.started


def test_fallback_does_not_hide_the_primary_provider_when_it_works():
    class Healthy(_WorkingProvider):
        name = "scrcpy-h264"

        def capture(self):
            return FrameRecord(png=b"", timestamp=0.0, width=W, height=H,
                               source=self.name)

    record = FallbackCapture(Healthy(), _WorkingProvider()).capture()

    assert record.source == "scrcpy-h264"
    assert record.meta["fallback"] is None


# --------------------------------------------------------------------- async
def test_async_capture_hands_out_the_newest_frame_and_ignores_older_ones():
    class Counting:
        name = "counting"

        def __init__(self):
            self.count = 0

        def capture(self):
            self.count += 1
            img = np.full((8, 8, 3), self.count % 250, dtype=np.uint8)
            return FrameRecord(png=b"", timestamp=0.0, width=8, height=8,
                               source="counting", bgr=img)

    inner = Counting()
    capture = AsyncCapture(inner, name="async", poll_interval=0.005)
    capture.start()
    try:
        first = capture.capture()
        time.sleep(0.05)
        second = capture.capture()
    finally:
        capture.stop()

    assert first.meta["sequence"] < second.meta["sequence"], "must advance, not replay"
    assert inner.count > 2, "the poller keeps producing while vision runs"
    assert capture._thread is None, "stop() must join the poll thread"


def test_async_capture_surfaces_poll_errors_after_startup():
    class AlwaysBroken:
        name = "always-broken"

        def capture(self):
            raise StreamInterrupted("device gone")

    capture = AsyncCapture(AlwaysBroken(), name="async-broken", poll_interval=0.01)
    capture.start()
    time.sleep(0.05)
    try:
        with pytest.raises(CaptureError, match="device gone"):
            capture.capture()
    finally:
        capture.stop()


# ------------------------------------------------------------- config wiring
def _config(backend: str, **overrides):
    from core.config import load_config

    return load_config(overrides={"capture": {"backend": backend, **overrides}})


def test_default_config_still_uses_adb_and_raw_screencap():
    from core.config import load_config

    config = load_config()
    assert config.get("capture.backend") == "adb"
    assert config.get("capture.raw_screencap") is True
    provider = build_capture(config, controller=object())
    assert isinstance(provider, AdbCapture)
    assert provider.use_raw is True


def test_adb_png_backend_forces_the_png_path_even_when_raw_is_enabled():
    provider = build_capture(_config("adb_png", raw_screencap=True), controller=object())
    assert isinstance(provider, AdbCapture)
    assert provider.use_raw is False


def test_scrcpy_backend_needs_a_serial_and_a_calibrated_size(tmp_path):
    with pytest.raises(ValueError, match="device serial"):
        build_capture(_config("scrcpy"), controller=object(), expected_size=(W, H))
    # A profile that is not on disk means no calibrated size: refuse rather than
    # invent 1612x720 or take it from `wm size` (which reports portrait here).
    import yaml

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(
        {"capture": {"backend": "scrcpy"},
         "vision": {"profile_path": "assets/profiles/missing.yaml"}}), encoding="utf-8")
    from core.config import load_config

    with pytest.raises(ValueError, match="calibrated frame size"):
        build_capture(load_config(str(cfg_file)), serial="dev")


def test_scrcpy_backend_uses_the_profile_size_and_honours_freshness():
    config = _config("scrcpy", buffer={"capacity": 1, "max_frame_age_seconds": 0.4})
    provider = build_capture(config, serial="dev")
    assert isinstance(provider, ScrcpyStreamCapture)
    assert (provider.width, provider.height) == (W, H), "profile size, not wm size"
    assert provider.freshness.max_age == 0.4
    assert provider.buffer.capacity == 1


def test_unknown_backend_names_the_valid_choices():
    with pytest.raises(ValueError, match="expected adb, adb_raw, adb_png or scrcpy"):
        build_capture(_config("telepathy"), controller=object())


# -------------------------------------------------------- real decode pipeline
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_scrcpy_provider_decodes_a_real_h264_stream_without_a_v4l2_device(tmp_path):
    """End-to-end: real MKV/H.264 stream → ffmpeg → BGR frames.

    A fake `scrcpy` binary writes a genuine H.264/MKV stream (built by ffmpeg's
    lavfi source, so no device is needed) and the provider decodes it with the
    real ffmpeg. This is the test that fails if the pipe layout or the rawvideo
    pixel format is wrong — the part the mocked tests cannot see.
    """
    sample = tmp_path / "sample.mkv"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"testsrc2=size={W}x{H}:rate=15", "-t", "4",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(sample)],
        check=True, timeout=120,
    )
    fake_scrcpy = tmp_path / "scrcpy"
    # The provider writes MKV into the FIFO path it passes as --record=<path>,
    # because scrcpy 5.0.1 cannot stream video over stdout. The fake must honour
    # that same contract or this test would pass against an argv that never works
    # on real hardware.
    fake_scrcpy.write_text(
        '#!/bin/sh\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        '    --record=*) out="${arg#--record=}" ;;\n'
        '  esac\n'
        'done\n'
        f'[ -n "$out" ] || {{ echo "no --record target" >&2; exit 2; }}\n'
        f'cat "{sample}" > "$out"\n',
        encoding="utf-8")
    fake_scrcpy.chmod(0o755)

    provider = ScrcpyStreamCapture("fake-device", width=W, height=H,
                                   scrcpy_path=str(fake_scrcpy),
                                   startup_timeout=20.0)
    try:
        provider.start()
        frames = [provider.capture() for _ in range(5)]
    finally:
        provider.stop()

    assert len(frames) == 5
    for record in frames:
        assert (record.width, record.height) == (W, H)
        assert record.bgr.shape == (H, W, 3)
        assert record.bgr.dtype == np.uint8
        assert int(record.bgr.std()) > 1, "testsrc2 has structure; flat means decode failed"
    sequences = [f.meta["sequence"] for f in frames]
    assert sequences == sorted(set(sequences)), "each read must be a new frame"
    assert provider.alive() is False, "stop() must reap both children"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_stream_that_ends_cleanly_serves_every_frame_then_reports_the_end(tmp_path):
    """A finite source is not corruption: drain it, then say the stream ended.

    Live scrcpy never ends cleanly, but a test source (and `scrcpy --record` of
    a fixed clip) does. Frames already decoded must stay readable — treating
    end-of-stream as corruption would make the provider discard valid pixels.
    """
    sample = tmp_path / "short.mkv"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"testsrc2=size={W}x{H}:rate=10", "-t", "0.5",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(sample)],
        check=True, timeout=120,
    )
    fake_scrcpy = tmp_path / "scrcpy"
    fake_scrcpy.write_text(
        '#!/bin/sh\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        '    --record=*) out="${arg#--record=}" ;;\n'
        '  esac\n'
        'done\n'
        f'[ -n "$out" ] || {{ echo "no --record target" >&2; exit 2; }}\n'
        f'cat "{sample}" > "$out"\n',
        encoding="utf-8")
    fake_scrcpy.chmod(0o755)

    provider = ScrcpyStreamCapture("fake-device", width=W, height=H,
                                   scrcpy_path=str(fake_scrcpy), startup_timeout=20.0)
    try:
        provider.start()
        reads = 0
        with pytest.raises(StreamInterrupted, match="ended"):
            for _ in range(40):
                provider.capture()
                reads += 1
        decoded = provider.buffer.sequence
    finally:
        provider.stop()

    # Reads skip frames on purpose (latest-frame-only); the sequence counter is
    # what proves every decoded frame was published.
    assert decoded >= 4, "a 0.5 s clip at 10 fps must be decoded, not dropped"
    assert reads >= 1, "at least one frame must reach a consumer"
    assert provider.ended is True
    assert provider.error is None, "clean end-of-stream is not an error"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_scrcpy_provider_reports_interruption_when_the_source_dies(tmp_path):
    """A source that exits mid-stream must raise, not spin or block."""
    fake_scrcpy = tmp_path / "scrcpy"
    fake_scrcpy.write_text("#!/bin/sh\nprintf 'not an mkv stream'\nexit 1\n", encoding="utf-8")
    fake_scrcpy.chmod(0o755)

    provider = ScrcpyStreamCapture("fake-device", width=W, height=H,
                                   scrcpy_path=str(fake_scrcpy),
                                   startup_timeout=5.0)
    with pytest.raises((StreamInterrupted, RuntimeError, TimeoutError)):
        provider.start()


def test_frame_image_prefers_the_decoded_array_for_streamed_frames():
    img = np.full((H, W, 3), 42, dtype=np.uint8)
    record = FrameRecord(png=b"", timestamp=0.0, width=W, height=H, bgr=img)
    assert frame_image(record) is img


def test_async_capture_keeps_metadata_and_png_with_the_selected_frame(monkeypatch):
    from core.screen_capture import encode_png
    from core.types import FrameRecord

    capture = AsyncCapture(inner=None)
    first = FrameRecord(encode_png(np.zeros((4, 5, 3), dtype=np.uint8)), 1, 5, 4,
                        "scrcpy", {"display_size": [10, 8]})
    second = FrameRecord(encode_png(np.ones((4, 5, 3), dtype=np.uint8)), 2, 5, 4)
    capture.buffer.publish(first.bgr, width=5, height=4, source=first.source, record=first)
    read = capture.buffer.latest

    def publish_after_read(*args, **kwargs):
        selected = read(*args, **kwargs)
        capture.buffer.publish(second.bgr, width=5, height=4, record=second)
        return selected

    monkeypatch.setattr(capture.buffer, "latest", publish_after_read)
    result = capture.capture()
    assert result.png == first.png
    assert result.timestamp == first.timestamp
    assert result.meta["display_size"] == [10, 8]
