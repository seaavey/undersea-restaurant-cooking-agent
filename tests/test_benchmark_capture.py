from tools.benchmark_capture import discover_frames, format_table, main, run_provider_benchmark, statistics
from core.adb_controller import FakeRunner


def test_adb_without_device_exits_two(capsys):
    runner = FakeRunner(devices_output="List of devices attached\n")
    assert main(["--adb", "--iterations", "1"], runner=runner) == 2
    assert "no ready ADB device" in capsys.readouterr().out


def test_provider_benchmark_emits_passive_latency_and_accuracy_fields():
    import numpy as np
    from core.screen_capture import encode_png
    from core.types import FrameRecord

    png = encode_png(np.zeros((720, 1612, 3), dtype=np.uint8))

    class Provider:
        def capture(self):
            return FrameRecord(png=png, timestamp=10.0, width=1612, height=720,
                               source="test", meta={"frame_age": 0.02,
                               "capture_latency": 0.01, "decode_latency": 0.001})

    class Detector:
        def detect(self, _frame, img=None):
            assert img is not None
            return type("Observation", (), {"customers": []})()

    class Planner:
        def plan(self, *_args, **_kwargs):
            return None

    scheduler = type("Scheduler", (), {"planner": Planner()})()
    result = run_provider_benchmark(Provider(), Detector(), scheduler, 3)

    # frame_age is reported in the same units as every other stage (ms) and
    # host-side only; a device capture age is never claimed.
    assert result["latency_ms"]["frame_age"]["p50"] == 20
    assert result["latency_ms"]["vision"]["p50"] is not None
    assert result["latency_ms"]["capture_to_decision"]["p50"] is not None
    assert result["frames"] == 3
    assert result["detection_accuracy"] is None
    assert "no game action sent" in result["action_latency_definition"]


def test_provider_benchmark_counts_capture_errors_without_inventing_frames():
    class BrokenProvider:
        name = "broken"

        def capture(self):
            raise RuntimeError("device gone")

    class Detector:
        def detect(self, _frame, img=None):
            return type("Observation", (), {"customers": []})()

    scheduler = type("Scheduler", (), {"planner": type("P", (), {"plan": lambda *a, **k: None})()})()

    result = run_provider_benchmark(BrokenProvider(), Detector(), scheduler, 5)

    assert result["frames"] == 0
    assert result["counters"]["startup_failures"] == 1
    assert result["fps"] is None
    assert result["latency_ms"].get("capture_to_decision", {}).get("p50") is None


def test_provider_benchmark_measures_a_real_scrcpy_stream(tmp_path):
    """The harness must work on the streaming provider, not just on mocks.

    A fake `scrcpy` binary emits a genuine H.264/MKV stream, so this exercises
    the real process chain, the real decoder, and the latest-frame buffer while
    measuring latency through the same code path the ADB providers use.
    """
    import shutil
    import subprocess

    import pytest

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")

    from core.screen_capture import ScrcpyStreamCapture

    width, height = 1612, 720
    sample = tmp_path / "stream.mkv"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"testsrc2=size={width}x{height}:rate=20", "-t", "8",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(sample)],
        check=True, timeout=120)
    fake_scrcpy = tmp_path / "scrcpy"
    # Must honour --record=<path>: the provider writes MKV into a FIFO because
    # scrcpy 5.0.1 cannot stream video to a stdout pipe (measured on device).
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

    class Detector:
        def detect(self, _frame, img=None):
            assert img is not None
            return type("Observation", (), {"customers": []})()

    class Planner:
        def plan(self, *_args, **_kwargs):
            return None

    scheduler = type("Scheduler", (), {"planner": Planner()})()
    provider = ScrcpyStreamCapture("fake", width=width, height=height,
                                   scrcpy_path=str(fake_scrcpy), startup_timeout=20.0)
    provider.start()
    try:
        result = run_provider_benchmark(provider, Detector(), scheduler, 40)
    finally:
        provider.stop()

    assert result["frames"] >= 5, "the harness must consume real decoded frames"
    assert result["fps"] is not None and result["fps"] > 0
    for stage in ("capture", "vision", "capture_to_decision"):
        assert result["latency_ms"][stage]["count"] == result["frames"]
    assert result["counters"].get("dropped_frames", 0) >= 0
    # Cold start is a startup cost, reported separately from the distribution.
    assert result["cold_start_capture_ms"] is not None
    assert provider.alive() is False


def test_statistics_percentiles_and_empty():
    assert statistics([1, 2, 3, 4, 5]) == {"p50": 3, "p95": 4.8, "mean": 3, "max": 5}
    assert statistics([7]) == {"p50": 7, "p95": 7, "mean": 7, "max": 7}
    assert statistics([]) == {"p50": None, "p95": None, "mean": None, "max": None}


def test_discover_frames_sorted_and_missing(tmp_path):
    (tmp_path / "b.png").touch()
    (tmp_path / "a.png").touch()
    (tmp_path / "x.jpg").touch()
    assert [p.name for p in discover_frames(tmp_path)] == ["a.png", "b.png"]
    assert discover_frames(tmp_path / "missing") == []


def test_summary_table_structure():
    rows = {"decode_png": {"p50": 1, "p95": 2, "mean": 1, "max": 2},
            "diff_score": {"p50": 2, "p95": 3, "mean": 2, "max": 3}}
    text = format_table(rows, 3.0)
    assert all(header in text for header in
               ("Stage", "p50 (ms)", "p95 (ms)", "mean (ms)", "max (ms)"))
    assert text.count("decode_png") == 1
