from pathlib import Path

from tools.benchmark_capture import discover_frames, format_table, statistics, main
from core.adb_controller import FakeRunner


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
    rows = {"decode_png": {"p50": 1, "p95": 2, "mean": 1, "max": 2}, "diff_score": {"p50": 2, "p95": 3, "mean": 2, "max": 3}}
    text = format_table(rows, 3.0)
    assert all(header in text for header in ("Stage", "p50 (ms)", "p95 (ms)", "mean (ms)", "max (ms)"))
    assert text.count("decode_png") == 1


def test_adb_without_device_exits_two(capsys):
    runner = FakeRunner(devices_output="List of devices attached\n")
    assert main(["--adb", "--iterations", "1"], runner=runner) == 2
    assert "unavailable: no device" in capsys.readouterr().out
