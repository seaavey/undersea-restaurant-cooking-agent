"""Replay a recording through the full perception/decision pipeline offline.

    python tools/replay_session.py logs/recordings/rec-20260101-120000
    python tools/replay_session.py <rec> --overlay out/   # annotated frames
    python tools/replay_session.py <rec> --expect labels.jsonl  # accuracy report
    python tools/replay_session.py <rec> --actions          # dry-run executor

Never touches ADB: the executor runs against a NullController so taps are
recorded, not sent.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.adb_controller import FakeRunner
from core.adb_controller import AdbController
from core.action_executor import ActionExecutor, SafetyGuard
from core.config import load_config
from core.cooking_scheduler import Planner, Scheduler
from core.decision_engine import build_decision_engine
from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.recipe_engine import RecipeBook
from core.recorder import ReplayCapture, load_annotations, load_recording
from core.screen_capture import crop_png, decode_png, diff_score, encode_png
from core.state_machine import CookingAgent, State
from core.timing import Clock
from core.vision_engine import TemplateLibrary, VisionEngine


class FakeClock(Clock):
    def __init__(self, start: float = 1000.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)

    def advance(self, seconds: float) -> None:
        self.t += seconds


def build_pipeline(config, profile, replay_frames, realtime_clock=False):
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                              defaults=config.section("vision"))
    engine = VisionEngine(library, config.section("vision"))
    detector = OrderDetector(engine, profile, config.section("vision"))
    recipes = RecipeBook(config.resolve_path(config.get("recipes.dir"))).load()
    planner = Planner(recipes, config.section("scheduling"), require_validated=True)
    scheduler = Scheduler(planner)
    controller = AdbController(serial="replay", runner=FakeRunner(png=replay_frames[0].png), dry_run=True)
    guard = SafetyGuard(profile, config.section("safety"), dry_run=True)
    executor = ActionExecutor(controller, None, profile, guard=guard, config=config.section("runtime"))
    executor.capture = _ReplayCaptureShim(replay_frames)
    decision = build_decision_engine(config.data)
    agent = CookingAgent(_ReplayCaptureShim(replay_frames), detector, scheduler, executor,
                         config.section("runtime"), decision_engine=decision,
                         clock=FakeClock())
    return agent, engine, scheduler, recipes


class _ReplayCaptureShim:
    """Feeds the NEXT frame to the executor without consuming agent frames twice."""

    def __init__(self, frames):
        self.frames = frames
        self.i = 0

    def capture(self):
        idx = min(self.i, len(self.frames) - 1)
        self.i += 1
        return self.frames[idx]


def evaluate_detections(frames, engine, detector, annotations, out_dir: Path | None) -> dict[str, Any]:
    stats = {"frames": 0, "customers_found": 0, "orders_found": 0, "order_correct": 0,
             "order_wrong": 0, "stations_found": 0, "misses": 0}
    from core.screen_capture import decode_png

    for idx, frame in enumerate(frames):
        obs = detector.detect(frame)
        img = decode_png(frame.png)
        stats["frames"] += 1
        stats["customers_found"] += len(obs.customers)
        stats["orders_found"] += sum(1 for c in obs.customers if c.item)
        stats["stations_found"] += len(obs.stations)
        gt = annotations.get(idx + 1) or annotations.get(idx) or []
        for label in gt:
            kind = label.get("kind")
            if kind == "order":
                want = label.get("item")
                got = [c.item for c in obs.customers]
                if want in got:
                    stats["order_correct"] += 1
                else:
                    stats["misses"] += 1
                stats["order_wrong"] += sum(1 for g in got if g and g != want)
        if out_dir is not None:
            annotated = engine.annotate(img, obs.raw_detections,
                                        {k: v for k, v in
                                         ((k, detector.profile.scaled_roi(k, obs.width, obs.height))
                                          for k in detector.profile.rois) if not v.is_empty()})
            for i, c in enumerate(obs.customers):
                color = (0, 0, 255) if c.item is None else (0, 200, 0)
                import cv2
                cv2.putText(annotated, f"{c.id}:{c.item or '?'}", (c.order_box.x, c.order_box.y2 + 12),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{idx + 1:06d}.png").write_bytes(encode_png(annotated))
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Replay a recording offline")
    ap.add_argument("recording")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--overlay", default=None, help="write annotated frames here")
    ap.add_argument("--expect", default=None, help="labels.jsonl with ground truth")
    ap.add_argument("--actions", action="store_true", help="run scheduler+executor dry-run")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args(argv)

    config = load_config(args.config if Path(args.config).exists() else None)
    profile_path = Path(args.profile or config.resolve_path(config.get("vision.profile_path")))
    profile = LayoutProfile.load(profile_path) if profile_path.exists() else LayoutProfile()
    if not profile.base_width:
        print(f"WARNING: no calibrated profile at {profile_path}; ROIs default to full frame")

    frames = load_recording(args.recording)
    if args.limit:
        frames = frames[: args.limit]
    print(f"loaded {len(frames)} frames from {args.recording}")
    if not frames:
        return 2
    annotations = load_annotations(args.expect) if args.expect else {}

    agent, engine, scheduler, recipes = build_pipeline(config, profile, frames)
    print(f"templates={len(engine.library)} recipes={len(recipes)} "
          f"(usable={len(recipes.usable())})")

    out_dir = Path(args.overlay) if args.overlay else None
    if args.actions:
        results = agent.run(max_steps=len(frames) * 2, realtime=False)
        actions = [r.action.as_dict() for r in results if r.action is not None]
        report: dict[str, Any] = {"actions": actions, "summary": agent.summary(),
                                  "recipe_errors": recipes.errors}
        print(f"decisions: {len(actions)}  served={agent.metrics['served']} "
              f"failed={agent.metrics['failed_actions']} unknown_frames={agent.metrics['unknown_frames']}")
        for a in actions[:20]:
            print("  ", a["type"], a.get("station") or a.get("customer") or "", a.get("reason"))
        if out_dir is not None:
            stats = evaluate_detections(frames, engine, agent.detector, annotations, out_dir)
            report["detection"] = stats
            print("detection:", json.dumps(stats))
    else:
        stats = evaluate_detections(frames, engine, agent.detector, annotations, out_dir)
        report = {"detection": stats, "recipe_errors": recipes.errors}
        print("detection:", json.dumps(stats))

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"report -> {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
