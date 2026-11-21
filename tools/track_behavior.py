"""Frame-by-frame behaviour tracking over a recorded clip.

    python tools/track_behavior.py logs/capture/clip.mp4 --out logs/analysis/clip
    python tools/track_behavior.py logs/capture/clip.mp4 --every 2 --annotate

What it produces (all from real decoded frames, nothing simulated):
    frames.jsonl  - per frame: detections (orders, customers, timer ratio),
                    frame signatures and the mean-abs diff against the previous
                    frame, i.e. an activity score
    timeline.json - coarse structure: segments of "idle" vs "active" frames,
                    order-set changes, and the frames where the visible order
                    set changed (a strong hint that the user served / a customer left)
    *.png         - optional annotated frames (--annotate)

It needs the same detection stack as the bot, so its output is directly
comparable with live observations.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config import load_config
from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.types import FrameRecord
from core.vision_engine import TemplateLibrary, VisionEngine


def read_frames(clip: Path, every: int):
    """Decode the clip with ffmpeg into BGR frames, yielding every Nth one."""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(clip)],
        capture_output=True, text=True, timeout=60)
    if probe.returncode != 0:
        raise RuntimeError(probe.stderr.strip() or "ffprobe failed")
    w, h = (int(v) for v in probe.stdout.strip().split(",")[:2])
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(clip), "-f", "rawvideo",
         "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
    size = w * h * 3
    idx = 0
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            if idx % every == 0:
                yield idx, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
            idx += 1
    finally:
        proc.stdout.close()
        proc.wait(timeout=60)


def signature(frame: np.ndarray, grid: int = 8) -> list[float]:
    """Coarse luminance signature on a grid: cheap 'did the screen change' probe."""
    small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (grid, grid),
                       interpolation=cv2.INTER_AREA)
    return [float(v) for v in small.reshape(-1)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="track behaviour in a recorded clip")
    ap.add_argument("clip")
    ap.add_argument("--every", type=int, default=1)
    ap.add_argument("--out", default=None)
    ap.add_argument("--annotate", action="store_true")
    ap.add_argument("--active-threshold", type=float, default=6.0,
                    help="mean abs diff above which a frame counts as 'active'")
    args = ap.parse_args(argv)

    clip = Path(args.clip)
    out = Path(args.out or f"logs/analysis/{clip.stem}")
    out.mkdir(parents=True, exist_ok=True)
    if args.annotate:
        (out / "annotated").mkdir(exist_ok=True)

    config = load_config("config.yaml" if Path("config.yaml").exists() else None)
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                              defaults=config.section("vision"))
    engine = VisionEngine(library, defaults=config.section("vision"))
    profile_path = Path("assets/profiles/itel_p661n_1612x720.yaml")
    profile = LayoutProfile.load(profile_path) if profile_path.exists() else LayoutProfile()
    detector = OrderDetector(engine, profile, config.section("vision"))

    rows: list[dict] = []
    prev_sig = None
    prev_gray = None
    lines = []
    for idx, frame in read_frames(clip, args.every):
        # FrameRecord carries PNG bytes only; hand the decoded BGR array to the
        # detector directly so no re-encoding happens per frame.
        rec = FrameRecord(png=b"", timestamp=float(idx),
                          width=frame.shape[1], height=frame.shape[0], source="recording")
        obs = detector.detect(rec, img=frame)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        diff = 0.0 if prev_gray is None else float(np.mean(
            cv2.absdiff(gray, cv2.resize(prev_gray, (gray.shape[1], gray.shape[0])))))
        sig = signature(frame)
        sig_delta = 0.0 if prev_sig is None else float(np.mean(np.abs(
            np.array(sig) - np.array(prev_sig))))
        prev_gray, prev_sig = gray, sig
        order_set = sorted(c.item or "?" for c in obs.customers)
        row = {
            "frame": idx,
            "active": diff > args.active_threshold,
            "diff": round(diff, 2),
            "sig_delta": round(sig_delta, 2),
            "orders": order_set,
            "customers": [{"id": c.id, "item": c.item, "tap": list(c.tap_point.as_tuple())}
                          for c in obs.customers],
            "stations": [{"id": s.id, "state": s.state} for s in obs.stations],
            "timer_ratio": obs.timer_ratio,
        }
        rows.append(row)
        lines.append(json.dumps(row))
        if args.annotate and (diff > args.active_threshold or idx % 10 == 0):
            vis = frame.copy()
            for c in obs.customers:
                b = c.order_box
                cv2.rectangle(vis, (b.x, b.y), (b.x2, b.y2), (0, 255, 0), 2)
                cv2.putText(vis, str(c.item), (b.x, max(12, b.y - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1, cv2.LINE_AA)
            cv2.imwrite(str(out / "annotated" / f"{idx:05d}.png"), vis)

    (out / "frames.jsonl").write_text("\n".join(lines))

    # --------------------------------------------------------- coarse timeline
    segments: list[dict] = []
    for row in rows:
        kind = "active" if row["active"] else "idle"
        if segments and segments[-1]["kind"] == kind:
            segments[-1]["end"] = row["frame"]
            segments[-1]["frames"] += 1
        else:
            segments.append({"kind": kind, "start": row["frame"], "end": row["frame"],
                             "frames": 1})
    changes = []
    last = None
    for row in rows:
        cur = tuple(row["orders"])
        if last is not None and cur != last:
            changes.append({"frame": row["frame"], "from": list(last), "to": list(cur)})
        last = cur
    timeline = {
        "clip": str(clip),
        "frames_analysed": len(rows),
        "active_frames": sum(1 for r in rows if r["active"]),
        "idle_frames": sum(1 for r in rows if not r["active"]),
        "segments": segments,
        "order_set_changes": changes,
        "timer_ratios": sorted({r["timer_ratio"] for r in rows if r["timer_ratio"] is not None}),
    }
    (out / "timeline.json").write_text(json.dumps(timeline, indent=2))
    print(json.dumps({k: timeline[k] for k in
                      ("frames_analysed", "active_frames", "idle_frames")}, indent=2))
    print(f"segments: {len(segments)}  order changes: {len(changes)}")
    for ch in changes[:12]:
        print("  ", ch)
    print(f"wrote {out}/frames.jsonl and {out}/timeline.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
