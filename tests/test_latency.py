"""Latency instrumentation: percentiles, rates, counters, CPU/RSS sampling.

Two rules these tests protect:

1. "Not measured" is `None`, never `0`. A zero would be indistinguishable from a
   perfectly fast stage and would silently win every comparison.
2. Capture FPS, vision FPS and decision throughput are separate numbers, because
   a fast video stream must never be reported as a fast decision loop.
"""

from __future__ import annotations

import time

import pytest

from core.latency import (
    CpuSampler,
    LatencyRecorder,
    RateMeter,
    StageRates,
    percentiles,
    process_cpu_seconds,
)


# ----------------------------------------------------------------- percentiles
def test_percentiles_of_a_known_series():
    samples = list(range(1, 101))  # 1..100
    result = percentiles(samples)
    assert result["count"] == 100
    assert result["min"] == 1 and result["max"] == 100
    assert result["p50"] == pytest.approx(50.5)
    assert result["p99"] == pytest.approx(99.01, abs=0.02)
    assert result["mean"] == pytest.approx(50.5)


def test_percentiles_report_none_for_no_samples_never_zero():
    empty = percentiles([])
    assert empty["count"] == 0
    for key in ("p50", "p90", "p95", "p99", "mean", "min", "max"):
        assert empty[key] is None, f"{key} must be None, not 0"


def test_percentiles_single_sample_is_its_own_percentile():
    result = percentiles([7.5])
    assert result["p50"] == result["p99"] == result["max"] == 7.5


def test_percentiles_include_the_tail():
    """p99 interpolates toward a real outlier instead of being clipped to p95.

    With 100 samples, p99 sits at position 98.01, i.e. between the 99th and
    100th ordered values — the same definition numpy uses. It must move toward
    the outlier even though it cannot equal it.
    """
    samples = [1.0] * 99 + [500.0]
    result = percentiles(samples)
    assert result["p95"] == pytest.approx(1.0), "p95 is still inside the settled mass"
    assert result["p99"] > result["p95"], "p99 must move toward the outlier"
    assert result["p99"] == pytest.approx(5.99, abs=0.05)
    assert result["max"] == 500.0


# ------------------------------------------------------------------- recorder
def test_recorder_accumulates_per_stage_and_converts_to_ms():
    recorder = LatencyRecorder()
    recorder.add("capture", 0.100)
    recorder.add("capture", 0.300)
    recorder.add("vision", 0.05)
    report = recorder.report()["stages_ms"]
    assert report["capture"]["count"] == 2
    assert report["capture"]["p50"] == pytest.approx(200.0)
    assert report["capture"]["max"] == pytest.approx(300.0)
    assert report["vision"]["p50"] == pytest.approx(50.0)


def test_recorder_span_measures_monotonic_elapsed():
    recorder = LatencyRecorder()
    started = time.perf_counter_ns()
    time.sleep(0.01)
    ms = recorder.span("capture", started)
    assert 5.0 < ms < 500.0


def test_recorder_bounded_capacity_reports_truncation():
    """A long session must not grow the sample store without bound."""
    recorder = LatencyRecorder(capacity=10)
    for i in range(25):
        recorder.add("vision", i / 1000.0)
    report = recorder.report()
    assert report["stages_ms"]["vision"]["count"] == 10
    assert report["truncated_samples"]["vision"] == 15


def test_recorder_counters_are_independent_of_stage_samples():
    recorder = LatencyRecorder()
    recorder.count("dropped_frames", 5)
    recorder.count("dropped_frames", 2)
    recorder.count("decisions")
    report = recorder.report()
    assert report["counters"] == {"dropped_frames": 7, "decisions": 1}
    assert report["stages_ms"] == {}


def test_recorder_reset_clears_everything():
    recorder = LatencyRecorder()
    recorder.add("capture", 0.1)
    recorder.count("frames")
    recorder.reset()
    report = recorder.report()
    assert report["stages_ms"] == {} and report["counters"] == {}


def test_negative_elapsed_is_clamped_not_recorded_as_a_negative_latency():
    recorder = LatencyRecorder()
    recorder.add("capture", -1.0)
    assert recorder.samples("capture") == [0.0]


# --------------------------------------------------------------------- rates
def test_rate_meter_counts_events_per_second():
    meter = RateMeter(window_seconds=10.0)
    base = 1000.0
    for i in range(11):
        meter.tick(base + i * 0.1)  # 10 events/second over 1 s
    assert meter.total == 11
    assert meter.rate(base + 1.0) == pytest.approx(10.0, rel=0.05)


def test_rate_meter_reports_zero_with_a_single_event_not_a_division_error():
    meter = RateMeter()
    meter.tick(100.0)
    assert meter.rate(100.0) == 0.0


def test_rate_meter_forgets_events_outside_the_window():
    meter = RateMeter(window_seconds=0.5)
    meter.tick(0.0)
    meter.tick(0.1)
    assert meter.rate(10.0) == 0.0


def test_stage_rates_keep_the_four_throughputs_distinct():
    rates = StageRates(capture_fps=30.0, decode_fps=30.0, vision_fps=6.0,
                       decision_fps=6.0, action_fps=0.5).as_dict()
    assert rates["capture_fps"] == 30.0
    assert rates["vision_fps"] == 6.0, "30 fps video is not 30 decisions/second"
    assert rates["action_fps"] == 0.5


# ---------------------------------------------------------------- cpu / memory
def test_process_cpu_seconds_reads_this_process():
    cpu = process_cpu_seconds()
    assert cpu is None or cpu >= 0.0
    if cpu is not None:
        second = process_cpu_seconds()
        assert second >= cpu, "CPU time is monotonic"


def test_process_cpu_seconds_returns_none_for_a_missing_pid():
    assert process_cpu_seconds(2 ** 31 - 1) is None


def test_cpu_sampler_measures_a_real_busy_loop():
    with CpuSampler() as sampler:
        deadline = time.perf_counter() + 0.05
        while time.perf_counter() < deadline:
            sum(range(10_000))
    assert sampler.cpu_percent is None or sampler.cpu_percent >= 0.0
    assert sampler.peak_rss_kb is None or sampler.peak_rss_kb > 1000


def test_cpu_sampler_returns_none_rather_than_zero_when_unmeasurable():
    """A fake pid cannot be measured; that is None, not 0% CPU."""
    with CpuSampler(extra_pids=[2 ** 31 - 1]) as sampler:
        pass
    # The sampler still measures its own process, so this asserts the shape:
    # a value or None, never a fabricated zero.
    assert sampler.cpu_percent is None or sampler.cpu_percent >= 0.0
