"""Latency statistics for the capture → decision → action pipeline.

Every stage is measured with `time.perf_counter_ns()`; nothing here reads a
wall clock, so a system clock jump (this laptop has done it mid-run) cannot
turn a 17 s round into 173 s.

Metric semantics that must not be blurred:

* `capture` is how long the *caller* waited for a usable frame. For a polling
  backend (ADB screencap) that includes the device's encode + USB transfer. For
  a streaming backend it includes only the wait for the next published frame,
  because the device work happened continuously in another thread.
* `frame_age` is measured from host reception, never from a device capture
  timestamp. There is no clock synchronisation between the phone and this host,
  so a cross-device age is NOT MEASURED and is never fabricated here.
* capture FPS, decode FPS, vision FPS and decision throughput are four
  different numbers. `StageRates` keeps them apart on purpose.

Percentiles use linear interpolation between the two nearest order statistics
(the same definition as numpy's default), so a report is reproducible without
numpy.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

# Stages instrumented end to end. Order is the pipeline order and is what the
# report prints; keep it in sync with `LatencyRecorder.stage()` call sites.
STAGES = (
    "capture",            # request → usable frame in the caller's hands
    "decode",             # H.264/PNG decode (streaming backends only)
    "validate",           # dimension/orientation/freshness checks
    "vision",             # detectors on one frame
    "plan",               # scheduler/planner decision
    "safety",             # guard checks before dispatch
    "dispatch",           # gesture actually sent to the device
    "verify",             # post-action confirmation
)


def percentiles(values: Iterable[float]) -> dict[str, float | int | None]:
    """p50/p90/p95/p99 + mean/min/max/count. Empty input reports None, never 0."""
    data = sorted(float(v) for v in values)
    if not data:
        return {"count": 0, "p50": None, "p90": None, "p95": None, "p99": None,
                "mean": None, "min": None, "max": None}

    def at(p: float) -> float:
        if len(data) == 1:
            return data[0]
        pos = (len(data) - 1) * p
        lo, hi = math.floor(pos), math.ceil(pos)
        if lo == hi:
            return data[lo]
        return data[lo] + (data[hi] - data[lo]) * (pos - lo)

    return {
        "count": len(data),
        "p50": at(0.50),
        "p90": at(0.90),
        "p95": at(0.95),
        "p99": at(0.99),
        "mean": sum(data) / len(data),
        "min": data[0],
        "max": data[-1],
    }


@dataclass
class StageRates:
    """Four throughput numbers that are easy to confuse and must not be."""

    capture_fps: float = 0.0
    decode_fps: float = 0.0
    vision_fps: float = 0.0
    decision_fps: float = 0.0
    action_fps: float = 0.0

    def as_dict(self) -> dict[str, float]:
        return {
            "capture_fps": round(self.capture_fps, 3),
            "decode_fps": round(self.decode_fps, 3),
            "vision_fps": round(self.vision_fps, 3),
            "decision_fps": round(self.decision_fps, 3),
            "action_fps": round(self.action_fps, 3),
        }


@dataclass
class LatencyRecorder:
    """Thread-safe bounded-per-stage sample store.

    `capacity` bounds memory: a 30 fps scrcpy session produces 1800 frames per
    minute and this process must survive an hour on 8 GB. Oldest samples are
    dropped when the ring is full, which biases the tail *downward*; the
    benchmark therefore reports `truncated` and runs bounded durations.
    """

    capacity: int = 4000
    _samples: dict[str, list[float]] = field(default_factory=dict)
    _counters: dict[str, int] = field(default_factory=dict)
    _truncated: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, stage: str, seconds: float) -> float:
        ms = max(0.0, float(seconds)) * 1000.0
        with self._lock:
            bucket = self._samples.setdefault(stage, [])
            bucket.append(ms)
            if len(bucket) > self.capacity:
                drop = len(bucket) - self.capacity
                del bucket[:drop]
                self._truncated[stage] = self._truncated.get(stage, 0) + drop
        return ms

    def span(self, stage: str, started_ns: int) -> float:
        """Record `stage` from a perf_counter_ns start; returns the elapsed ms."""
        return self.add(stage, (time.perf_counter_ns() - started_ns) / 1e9)

    def count(self, key: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + int(amount)

    def counter(self, key: str) -> int:
        with self._lock:
            return int(self._counters.get(key, 0))

    def samples(self, stage: str) -> list[float]:
        with self._lock:
            return list(self._samples.get(stage, ()))

    def report(self) -> dict[str, Any]:
        with self._lock:
            snapshot = {stage: list(vals) for stage, vals in self._samples.items()}
            counters = dict(self._counters)
            truncated = dict(self._truncated)
        return {
            "stages_ms": {stage: percentiles(vals) for stage, vals in sorted(snapshot.items())},
            "counters": counters,
            "truncated_samples": truncated,
        }

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()
            self._counters.clear()
            self._truncated.clear()


class RateMeter:
    """Monotonic event counter → events/second over a sliding window.

    Used for the four distinct FPS numbers (capture, decode, vision, decision)
    so that "30 fps video" is never reported as "30 decisions per second".
    """

    def __init__(self, window_seconds: float = 5.0):
        self.window = max(0.1, float(window_seconds))
        self._events: list[float] = []
        self._total = 0
        self._lock = threading.Lock()

    def tick(self, now: float | None = None) -> None:
        moment = time.monotonic() if now is None else now
        with self._lock:
            self._total += 1
            self._events.append(moment)
            cutoff = moment - self.window
            if self._events and self._events[0] < cutoff:
                self._events = [t for t in self._events if t >= cutoff]

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    def rate(self, now: float | None = None) -> float:
        moment = time.monotonic() if now is None else now
        with self._lock:
            recent = [t for t in self._events if t >= moment - self.window]
            if len(recent) < 2:
                return 0.0
            span = recent[-1] - recent[0]
            return (len(recent) - 1) / span if span > 0 else 0.0

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
            self._total = 0


def process_cpu_seconds(pid: int | None = None) -> float | None:
    """User+system CPU seconds for `pid` (default: this process), via /proc.

    Returns None rather than 0.0 when /proc is unavailable: "not measured" and
    "used no CPU" must never print the same value. psutil is not a dependency
    of this project and is not required for this number.
    """
    import os

    target = os.getpid() if pid is None else int(pid)
    try:
        stat = open(f"/proc/{target}/stat", encoding="ascii").read()
    except OSError:
        return None
    # The comm field is parenthesised and may itself contain spaces and ')'.
    # Splitting the whole line shifts every later field, so cut at the LAST ')'.
    close = stat.rfind(")")
    if close < 0:
        return None
    fields = stat[close + 2:].split()
    # After comm: state=0, ppid=1, ... utime=11, stime=12 (proc_pid_stat(5)).
    try:
        utime, stime = int(fields[11]), int(fields[12])
    except (ValueError, IndexError):
        return None
    try:
        ticks = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):  # pragma: no cover - platform dependent
        return None
    return (utime + stime) / float(ticks)


class CpuSampler:
    """Context manager: process CPU% plus peak RSS over a benchmark window."""

    def __init__(self, extra_pids: Iterable[int] = ()):
        self.extra_pids = [int(p) for p in extra_pids]
        self.before: dict[int, float | None] = {}
        self.started = 0.0
        self.cpu_percent: float | None = None
        self.peak_rss_kb: int | None = None

    def __enter__(self) -> "CpuSampler":
        import os

        self.started = time.perf_counter()
        pids = [os.getpid(), *self.extra_pids]
        self.before = {pid: process_cpu_seconds(pid) for pid in pids}
        self.peak_rss_kb = _rss_kb(os.getpid())
        return self

    def __exit__(self, *_exc) -> None:
        import os

        elapsed = time.perf_counter() - self.started
        pids = [os.getpid(), *self.extra_pids]
        total = 0.0
        measured = False
        for pid in pids:
            now_cpu = process_cpu_seconds(pid)
            before = self.before.get(pid)
            if now_cpu is None or before is None:
                continue
            total += now_cpu - before
            measured = True
        self.cpu_percent = (100.0 * total / elapsed) if measured and elapsed > 0 else None
        peak = _rss_kb(os.getpid())
        if peak is None:
            self.peak_rss_kb = self.peak_rss_kb
        elif self.peak_rss_kb is None:
            self.peak_rss_kb = peak
        else:
            self.peak_rss_kb = max(peak, self.peak_rss_kb)


def _rss_kb(pid: int) -> int | None:
    try:
        for line in open(f"/proc/{pid}/status", encoding="ascii"):
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None
