"""Capture/perception benchmark: provider latency, throughput and accuracy.

This tool never sends input. Every mode is read-only:

    --provider adb_png     single-provider measurement (adb PNG screencap)
    --provider adb_raw     single-provider measurement (raw screencap)
    --provider scrcpy      single-provider measurement (persistent H.264)
    --compare-providers    all three back to back on one device, one scene
    --frames DIR           offline replay of stored PNGs (no device at all)

Metric definitions, because they are NOT interchangeable:

* ``capture``        caller wait for a usable frame.
                     - polling backends: the whole device capture + USB transfer.
                     - streaming backends: only the wait for the next published
                       frame, because device work happened in another thread.
                     Comparing the two directly understates the stream advantage;
                     the honest cross-provider number is ``capture_to_decision``.
* ``decode``         H.264/PNG decode time (streaming backends report their own).
* ``vision``         detectors on one frame.
* ``plan``           scheduler/planner decision.
* ``frame_age``      host residence time (receive → read). NOT device age: there
                     is no clock sync between the phone and this host.
* ``capture_to_decision``  frame request → planner decision = capture + decode +
                     vision + plan. The acceptance target (20% better p95 vs
                     adb_raw) is defined on this number.

Cold start is measured separately from steady state: the first scrcpy iteration
pays for the server push, probe and first keyframe. ``cold_start_capture_ms`` is
reported on its own so a startup cost is never averaged into per-frame latency.

Usage::

    .venv/bin/python tools/benchmark_capture.py --provider adb_raw --duration 30
    .venv/bin/python tools/benchmark_capture.py --provider scrcpy  --duration 30
    .venv/bin/python tools/benchmark_capture.py --compare-providers --duration 30
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.adb_controller import AdbController, AdbError
from core.config import load_config
from core.cooking_scheduler import Planner, Scheduler, WorldState
from core.latency import CpuSampler, LatencyRecorder, percentiles
from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.recipe_engine import RecipeBook
from core.screen_capture import (
    AdbCapture,
    ScrcpyStreamCapture,
    decode_png,
    diff_score,
    frame_image,
)
from core.types import FrameRecord
from core.vision_engine import TemplateLibrary, VisionEngine

PROVIDERS = ("adb_png", "adb_raw", "scrcpy")
STAGES = ("decode_png", "order_detect", "diff_score", "synthetic_cycle")

# Stage definitions, so a number from this table is not quoted as something it is not:
#
#   decode_png       cv2.imdecode of a stored PNG -> BGR array. Offline only; the
#                    streaming path never decodes PNG (it reads `bgr`).
#   order_detect     full detector.detect() on one frame.
#   diff_score       called here with PNG *bytes*, so it includes two imdecode calls.
#                    The live verifier passes already-decoded arrays via
#                    frame_image(), which measured 7.26 ms p50 for the same work --
#                    the ~108 ms this stage reports is mostly PNG decoding, not the
#                    difference. Do not read it as a per-action live cost.
#   synthetic_cycle  decode + detect + diff on one frame, i.e. the offline analogue
#                    of a tick on stored PNGs.


def statistics(values: list[float]) -> dict[str, float | None]:
    """Summary used by the offline stage table (kept for API compatibility)."""
    stats = percentiles(values)
    return {"p50": stats["p50"], "p95": stats["p95"], "mean": stats["mean"],
            "max": stats["max"]}


def discover_frames(directory: str | Path) -> list[Path]:
    path = Path(directory)
    return sorted(path.glob("*.png")) if path.is_dir() else []


def format_table(rows: dict[str, dict], cycle_rate: float | None) -> str:
    headers = ("Stage", "p50 (ms)", "p95 (ms)", "mean (ms)", "max (ms)")
    out = [" | ".join(headers), "-|-|-|-|-"]
    for name in rows:
        s = rows[name]
        vals = ["n/a" if s[k] is None else f"{s[k]:.3f}" for k in ("p50", "p95", "mean", "max")]
        out.append(" | ".join((name, *vals)))
    out.append(f"End-to-end cycle rate: {cycle_rate:.3f} cycles/s"
               if cycle_rate is not None else "End-to-end cycle rate: unavailable")
    return "\n".join(out)


def build_detector(config):
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                              defaults=config.section("vision"))
    engine = VisionEngine(library, config.section("vision"))
    profile_path = config.resolve_path(config.get("vision.profile_path"))
    profile = LayoutProfile.load(profile_path) if profile_path.exists() else LayoutProfile()
    detector = OrderDetector(engine, profile, config.section("vision"))
    recipes = RecipeBook(config.resolve_path(config.get("recipes.dir"))).load()
    planner = Planner(recipes, config.section("scheduling"), require_validated=True)
    return detector, Scheduler(planner), recipes


# --------------------------------------------------------------- offline stages
def run_benchmark(pngs: list[bytes], iterations: int, detector, scheduler) -> tuple[dict, float]:
    if not pngs:
        raise ValueError("no PNG frames available")
    # Decoding every frame up front is the input validation this benchmark relies
    # on; only the results are unused, so keep the decode and drop the binding.
    for p in pngs:
        decode_png(p)
    rows = {stage: [] for stage in STAGES}
    cycles_started = time.perf_counter()
    for i in range(iterations):
        png = pngs[i % len(pngs)]
        t = time.perf_counter()
        img = decode_png(png)
        rows["decode_png"].append((time.perf_counter() - t) * 1000)
        frame = FrameRecord(png=png, timestamp=0, width=img.shape[1], height=img.shape[0],
                            source="benchmark")
        t = time.perf_counter()
        detector.detect(frame, img=img)
        rows["order_detect"].append((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        diff_score(pngs[i % len(pngs)], pngs[(i + 1) % len(pngs)])
        rows["diff_score"].append((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        # The complete offline cycle reuses decoded pixels, detects, then plans.
        cycle_img = decode_png(png)
        cycle_frame = FrameRecord(png=png, timestamp=0, width=cycle_img.shape[1],
                                  height=cycle_img.shape[0], source="benchmark")
        cycle_obs = detector.detect(cycle_frame, img=cycle_img)
        scheduler.planner.plan(cycle_obs, WorldState(), now=float(i))
        rows["synthetic_cycle"].append((time.perf_counter() - t) * 1000)
    elapsed = time.perf_counter() - cycles_started
    return {stage: statistics(vals) for stage, vals in rows.items()}, (
        iterations / elapsed if elapsed else 0.0)


# ------------------------------------------------------------ provider benchmark
def run_provider_benchmark(provider, detector, scheduler, iterations: int,
                           reference: list[str] | None = None,
                           duration: float | None = None,
                           warmup: int = 0) -> dict[str, Any]:
    """Measure one provider end to end, read-only.

    `iterations` and `duration` are both caps; whichever is reached first stops
    the run. A scrcpy run is normally duration-bounded (frames arrive at the
    device's rate) while an ADB run is iteration-bounded (each capture costs
    ~0.6-0.9 s), so the harness supports both and reports which one applied.
    """
    recorder = LatencyRecorder()
    detections: list[list[tuple[str, tuple[tuple[str, int], ...]]]] = []
    frames = 0
    consecutive_errors = 0
    cold_start_ms: float | None = None
    warm_starts: list[float] = []
    started_all = time.perf_counter()
    while True:
        if duration is None and frames >= iterations:
            break
        if duration is not None and (time.perf_counter() - started_all) >= duration:
            break
        loop_started = time.perf_counter()
        t_capture = time.perf_counter_ns()
        try:
            frame = provider.capture()
        except (RuntimeError, TimeoutError, OSError, ValueError) as exc:
            recorder.count("capture_errors")
            recorder.count(f"capture_error:{type(exc).__name__}")
            consecutive_errors += 1
            if frames == 0:
                recorder.count("startup_failures")
                break
            # A provider that keeps failing is not producing data: without this
            # cap an ended/failed stream would spin until --duration expires (or
            # forever when only --iterations was given).
            if consecutive_errors >= 3:
                recorder.count("aborted_after_repeated_errors")
                break
            continue
        consecutive_errors = 0
        capture_ms = recorder.span("capture", t_capture)
        if frames == 0:
            cold_start_ms = capture_ms
        elif frames <= warmup:
            warm_starts.append(capture_ms)
        t_decode = time.perf_counter_ns()
        img = frame_image(frame)
        recorder.span("decode", t_decode)
        t_vision = time.perf_counter_ns()
        observation = detector.detect(frame, img=img)
        recorder.span("vision", t_vision)
        t_plan = time.perf_counter_ns()
        scheduler.planner.plan(observation, WorldState(), now=time.perf_counter())
        recorder.span("plan", t_plan)

        meta = getattr(frame, "meta", {}) or {}
        age = meta.get("frame_age")
        if isinstance(age, (int, float)):
            recorder.add("frame_age", float(age))
        dropped = meta.get("dropped_frames")
        if isinstance(dropped, int) and dropped:
            recorder.count("dropped_frames", dropped)
        if meta.get("fallback"):
            recorder.count("fallback_frames")
        frames += 1
        recorder.count("frames")
        # capture → decision: everything that must happen before an action can be
        # proposed. Defined identically for every provider.
        recorder.add("capture_to_decision", (time.perf_counter() - loop_started))
        detections.append([(c.id, tuple(c.items)) for c in observation.customers])
    elapsed = time.perf_counter() - started_all

    stats = recorder.report()
    accuracy = None
    if reference:
        matches = 0
        compared = min(frames, len(reference))
        for i in range(compared):
            expected = json.loads(reference[i % len(reference)])
            matches += detections[i] == [tuple((c[0], tuple(tuple(x) for x in c[1])))
                                        for c in expected]
        accuracy = matches / compared if compared else None

    return {
        "provider": getattr(provider, "name", "unknown"),
        "frames": frames,
        "duration_seconds": round(elapsed, 3),
        # Zero frames is NOT "0 fps": nothing was measured. A fabricated 0.0
        # would read as a working-but-slow provider in every later comparison.
        "fps": round(frames / elapsed, 3) if (frames and elapsed) else None,
        "cold_start_capture_ms": None if cold_start_ms is None else round(cold_start_ms, 2),
        "warmup_capture_ms": warm_starts[:] or None,
        "latency_ms": stats["stages_ms"],
        "counters": stats["counters"],
        "truncated_samples": stats["truncated_samples"],
        "detection_accuracy": accuracy,
        "action_latency_definition": "planner decision only; no game action sent",
    }


# ---------------------------------------------------------------- provider setup
def make_provider(kind: str, controller, config, serial: str, size: tuple[int, int],
                  max_fps: int | None = None) -> Any:
    if kind == "adb_png":
        return AdbCapture(controller=controller, use_raw=False)
    if kind == "adb_raw":
        return AdbCapture(controller=controller, use_raw=True)
    if kind == "scrcpy":
        return ScrcpyStreamCapture(
            serial, width=size[0], height=size[1],
            max_fps=int(max_fps or config.get("capture.scrcpy.max_fps") or 30),
            scrcpy_path=str(config.get("capture.scrcpy_path") or "scrcpy"),
            video_bit_rate=str(config.get("capture.scrcpy.video_bit_rate") or "8M"),
            startup_timeout=float(config.get("capture.scrcpy.startup_timeout_seconds") or 10.0),
            fps_mode=str(config.get("capture.scrcpy.fps_mode") or ""),
        )
    raise ValueError(f"unknown provider {kind!r}; expected one of {PROVIDERS}")


def _device(config, runner=None):
    controller = AdbController(serial=config.get("device.serial"),
                               adb_path=config.get("device.adb_path", "adb"),
                               runner=runner)
    devices = [device for device in controller.devices() if device.ready]
    if not devices:
        return controller, None
    return controller, devices[0]


def _run_one(kind: str, controller, config, serial: str, size, detector, scheduler,
             iterations: int, duration: float | None, warmup: int,
             max_fps: int | None = None) -> dict[str, Any]:
    provider = make_provider(kind, controller, config, serial, size, max_fps=max_fps)
    child_pids: list[int] = []
    started = hasattr(provider, "start")
    try:
        if started:
            provider.start()
            for attr in ("_process", "_ffmpeg"):
                proc = getattr(provider, attr, None)
                pid = getattr(proc, "pid", None)
                if pid:
                    child_pids.append(int(pid))
        with CpuSampler(extra_pids=child_pids) as cpu:
            result = run_provider_benchmark(provider, detector, scheduler, iterations,
                                            duration=duration, warmup=warmup)
        result["cpu_percent"] = None if cpu.cpu_percent is None else round(cpu.cpu_percent, 1)
        result["peak_rss_kb"] = cpu.peak_rss_kb
        result["child_processes"] = len(child_pids)
    finally:
        if started and hasattr(provider, "stop"):
            provider.stop()
    return result


def main(argv: list[str] | None = None, runner=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--frames", help="offline replay of stored PNG frames")
    group.add_argument("--provider", choices=PROVIDERS,
                       help="single-provider live benchmark (read-only)")
    group.add_argument("--compare-providers", action="store_true",
                       help="adb_png, adb_raw and scrcpy back to back; never sends input")
    group.add_argument("--adb", action="store_true", help="alias for --provider adb_png")
    ap.add_argument("--iterations", type=int, default=3)
    ap.add_argument("--duration", type=float, default=None,
                    help="seconds per provider (omit to use --iterations)")
    ap.add_argument("--warmup", type=int, default=0,
                    help="iterations treated as warmup (reported separately)")
    ap.add_argument("--scrcpy-path", default=None)
    ap.add_argument("--max-fps", type=int, default=None,
                    help="scrcpy --max-fps override (the device encoder rate). "
                         "Decoding faster than the consumer needs costs vision "
                         "time on a 4-thread CPU; measure before raising it.")
    ap.add_argument("--width", type=int, default=1612, help="validated landscape frame width")
    ap.add_argument("--height", type=int, default=720, help="validated landscape frame height")
    ap.add_argument("--json-out", help="write the full report here")
    args = ap.parse_args(argv)
    if args.iterations < 1:
        ap.error("--iterations must be at least 1")
    if args.duration is not None and args.duration <= 0:
        ap.error("--duration must be positive")

    if args.frames:
        return _offline(args)

    config = load_config()
    if args.scrcpy_path:
        config = config.with_overrides({"capture": {"scrcpy_path": args.scrcpy_path}})
    size = (args.width, args.height)
    controller, device = _device(config, runner=runner)
    if device is None:
        print("Benchmark unavailable: no ready ADB device")
        return 2
    if size != (1612, 720):
        print("Benchmark refused: dimensions must match the calibrated 1612x720 profile")
        return 2
    detector, scheduler, recipes = build_detector(config)

    kinds = PROVIDERS if args.compare_providers else (
        ("adb_png",) if args.adb else (args.provider,))
    results: dict[str, Any] = {}
    for kind in kinds:
        try:
            results[kind] = _run_one(kind, controller, config, device.serial, size,
                                     detector, scheduler, args.iterations,
                                     args.duration, args.warmup,
                                     max_fps=args.max_fps)
        except (AdbError, RuntimeError, TimeoutError, ValueError) as exc:
            results[kind] = {"provider": kind, "error": f"{type(exc).__name__}: {exc}"}
    report = {
        "mode": "provider comparison" if args.compare_providers else "single-provider",
        "device": device.serial,
        "resolution": list(size),
        "recipes_usable": len(recipes.usable()),
        "results": results,
        "safety": "read-only: no taps, no swipes, no game-state changes",
        "metric_notes": {
            "capture": "caller wait for a usable frame (streaming: wait only; "
                       "device work happens off-thread)",
            "frame_age": "host reception age; device capture age is NOT MEASURED",
            "capture_to_decision": "frame request → planner decision",
        },
    }
    _print_report(report)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2, default=str),
                                       encoding="utf-8")
    return 0 if all("error" not in r for r in results.values()) else 1


def _offline(args) -> int:
    files = discover_frames(args.frames)
    if not files:
        print(f"No PNG frames found in {args.frames}")
        return 2
    pngs = [p.read_bytes() for p in files]
    config = load_config()
    detector, scheduler, recipes = build_detector(config)
    stats, rate = run_benchmark(pngs, args.iterations, detector, scheduler)
    label = "Offline stored frames (not live capture)"
    print(label)
    print(f"frames={len(pngs)} iterations={args.iterations} recipes={len(recipes)} "
          f"(usable={len(recipes.usable())})")
    print(format_table(stats, rate))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(
            {"mode": label, "iterations": args.iterations, "stages": stats,
             "cycles_per_second": rate}, indent=2), encoding="utf-8")
    return 0


def _fmt(value, unit: str = "") -> str:
    if value is None:
        return "NOT MEASURED"
    if isinstance(value, float):
        return f"{value:.2f}{unit}"
    return f"{value}{unit}"


def _print_report(report: dict[str, Any]) -> None:
    print(f"mode: {report['mode']}  device: {report['device']}  "
          f"resolution: {report['resolution'][0]}x{report['resolution'][1]}")
    print(report["safety"])
    header = ("provider", "frames", "fps", "capture p50", "capture p95",
              "capture→decision p50", "capture→decision p95", "vision p50",
              "dropped", "cpu%", "errors")
    print(" | ".join(header))
    for kind, result in report["results"].items():
        if "error" in result:
            print(f"{kind} | ERROR: {result['error']}")
            continue
        lat = result["latency_ms"]

        def stage(name, key):
            entry = lat.get(name) or {}
            return entry.get(key)

        print(" | ".join((
            kind,
            str(result["frames"]),
            _fmt(result["fps"]),
            _fmt(stage("capture", "p50"), "ms"),
            _fmt(stage("capture", "p95"), "ms"),
            _fmt(stage("capture_to_decision", "p50"), "ms"),
            _fmt(stage("capture_to_decision", "p95"), "ms"),
            _fmt(stage("vision", "p50"), "ms"),
            str(result["counters"].get("dropped_frames", 0)),
            _fmt(result.get("cpu_percent"), "%"),
            str(result["counters"].get("capture_errors", 0)),
        )))
    print("\nfull per-stage percentiles:")
    for kind, result in report["results"].items():
        if "error" in result:
            continue
        print(f"- {kind} ({result['provider']}), cold start "
              f"{_fmt(result.get('cold_start_capture_ms'), 'ms')}")
        for stage, stats in result["latency_ms"].items():
            print(f"    {stage:22s} n={stats['count']:<6} "
                  f"p50={_fmt(stats['p50'], 'ms'):>12} "
                  f"p95={_fmt(stats['p95'], 'ms'):>12} "
                  f"p99={_fmt(stats['p99'], 'ms'):>12} "
                  f"max={_fmt(stats['max'], 'ms'):>12}")


if __name__ == "__main__":
    raise SystemExit(main())
