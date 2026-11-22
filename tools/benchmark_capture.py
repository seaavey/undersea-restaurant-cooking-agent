"""Offline capture/perception benchmark; does not issue device actions."""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.adb_controller import AdbController, AdbError, SubprocessAdbRunner
from core.config import load_config
from core.cooking_scheduler import Planner, Scheduler, WorldState
from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.recipe_engine import RecipeBook
from core.screen_capture import decode_png, diff_score
from core.types import FrameRecord
from core.vision_engine import TemplateLibrary, VisionEngine

STAGES = ("decode_png", "order_detect", "diff_score", "synthetic_cycle")


def statistics(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"p50": None, "p95": None, "mean": None, "max": None}
    ordered = sorted(values)
    def percentile(p: float) -> float:
        pos = (len(ordered) - 1) * p
        lo, hi = math.floor(pos), math.ceil(pos)
        return ordered[lo] * (hi - pos) + ordered[hi] * (pos - lo) if lo != hi else ordered[lo]
    return {"p50": percentile(.5), "p95": percentile(.95),
            "mean": sum(ordered) / len(ordered), "max": max(ordered)}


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
    out.append(f"End-to-end cycle rate: {cycle_rate:.3f} cycles/s" if cycle_rate is not None else "End-to-end cycle rate: unavailable")
    return "\n".join(out)


def build_detector(config):
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")), defaults=config.section("vision"))
    engine = VisionEngine(library, config.section("vision"))
    profile_path = config.resolve_path(config.get("vision.profile_path"))
    profile = LayoutProfile.load(profile_path) if profile_path.exists() else LayoutProfile()
    detector = OrderDetector(engine, profile, config.section("vision"))
    recipes = RecipeBook(config.resolve_path(config.get("recipes.dir"))).load()
    planner = Planner(recipes, config.section("scheduling"), require_validated=True)
    return detector, Scheduler(planner), recipes


def run_benchmark(pngs: list[bytes], iterations: int, detector, scheduler) -> tuple[dict, float]:
    if not pngs:
        raise ValueError("no PNG frames available")
    images = [decode_png(p) for p in pngs]
    rows = {stage: [] for stage in STAGES}
    cycles_started = time.perf_counter()
    for i in range(iterations):
        png = pngs[i % len(pngs)]
        t = time.perf_counter(); img = decode_png(png); rows["decode_png"].append((time.perf_counter()-t)*1000)
        frame = FrameRecord(png=png, timestamp=0, width=img.shape[1], height=img.shape[0], source="benchmark")
        t = time.perf_counter(); obs = detector.detect(frame, img=img); rows["order_detect"].append((time.perf_counter()-t)*1000)
        t = time.perf_counter(); diff_score(pngs[i % len(pngs)], pngs[(i+1) % len(pngs)]); rows["diff_score"].append((time.perf_counter()-t)*1000)
        t = time.perf_counter()
        # The complete offline cycle reuses decoded pixels, detects, then plans.
        cycle_img = decode_png(png)
        cycle_frame = FrameRecord(png=png, timestamp=0, width=cycle_img.shape[1], height=cycle_img.shape[0], source="benchmark")
        cycle_obs = detector.detect(cycle_frame, img=cycle_img)
        scheduler.planner.plan(cycle_obs, WorldState(), now=float(i))
        rows["synthetic_cycle"].append((time.perf_counter()-t)*1000)
    elapsed = time.perf_counter() - cycles_started
    return {stage: statistics(vals) for stage, vals in rows.items()}, iterations / elapsed if elapsed else 0.0


def main(argv: list[str] | None = None, runner=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--frames")
    group.add_argument("--adb", action="store_true")
    ap.add_argument("--iterations", type=int, default=3)
    ap.add_argument("--json-out")
    args = ap.parse_args(argv)
    if args.iterations < 1:
        ap.error("--iterations must be at least 1")
    if args.adb:
        try:
            controller = AdbController(runner=runner) if runner else AdbController()
            if not any(d.ready for d in controller.devices()):
                print("ADB benchmark unavailable: no device")
                return 2
            # This benchmark never triggers any device-side action.
            pngs = [controller.screencap_png() for _ in range(args.iterations)]
        except AdbError as exc:
            print(f"ADB benchmark unavailable: {exc}")
            return 2
        label = "ADB live capture + pipeline"
    else:
        files = discover_frames(args.frames)
        if not files:
            print(f"No PNG frames found in {args.frames}")
            return 2
        pngs = [p.read_bytes() for p in files]
        label = "Offline stored frames (not live capture)"
    config = load_config()
    detector, scheduler, recipes = build_detector(config)
    stats, rate = run_benchmark(pngs, args.iterations, detector, scheduler)
    table = format_table(stats, rate)
    print(label)
    print(f"frames={len(pngs)} iterations={args.iterations} recipes={len(recipes)} (usable={len(recipes.usable())})")
    print(table)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({"mode": label, "iterations": args.iterations, "stages": stats, "cycles_per_second": rate}, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
