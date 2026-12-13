"""Real-device calibration from YOUR screenshots (no guessed UI knowledge).

    python tools/archive/calibrate_real.py --init              # one-off: bind daemon to device
    python tools/archive/calibrate_real.py --grab lobby.png    # harvest into logs/capture
    python tools/archive/calibrate_real.py --doctor            # profile/template coverage
    python tools/archive/calibrate_real.py --match <png>       # what does the current library see?

Hands-free grid calibration (tap cells on the device, bot records what changed):

    python tools/archive/calibrate_real.py --grid x y w h --cell 120 --name tapgrid_kitchen
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import cv2
import numpy as np

from core.config import load_config
from core.layout_profile import ROI_NAMES, LayoutProfile
from core.screen_capture import decode_png, image_size
from core.types import Box
from core.vision_engine import TemplateLibrary, VisionEngine


def adb(*args: str, timeout: float = 30.0) -> bytes:
    proc = subprocess.run(["adb", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, check=False)
    if proc.returncode != 0:
        raise SystemExit(f"adb {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
    return proc.stdout


def grab(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    png = adb("exec-out", "screencap", "-p")
    if png[:4] != b"\x89PNG":
        raise SystemExit("screencap did not return PNG")
    path.write_bytes(png)
    w, h = image_size(png)
    print(f"captured {path} ({w}x{h}, {len(png)} bytes)")
    return path


def screen_size() -> tuple[int, int]:
    out = adb("shell", "wm", "size").decode()
    for line in out.splitlines():
        if "size:" in line:
            w, h = line.split(":")[1].strip().split("x")
            return int(w), int(h)
    raise SystemExit(f"cannot parse wm size: {out!r}")


def tap(x: int, y: int, settle: float = 0.0) -> None:
    adb("shell", "input", "tap", str(int(x)), str(int(y)))
    if settle:
        time.sleep(settle)


def doctor(config) -> int:
    profile_path = config.resolve_path(config.get("vision.profile_path"))
    template_dir = config.resolve_path(config.get("vision.template_dir"))
    report = {"profile": str(profile_path), "templates": str(template_dir)}
    if profile_path.exists():
        prof = LayoutProfile.load(profile_path)
        report["profile_base"] = [prof.base_width, prof.base_height]
        report["rois"] = sorted(prof.rois)
        report["missing_rois"] = [n for n in ROI_NAMES if n not in prof.rois]
        report["anchors"] = sorted(prof.anchors)
        report["forbidden"] = len(prof.forbidden)
    else:
        report["profile_missing"] = True
    lib = TemplateLibrary(template_dir, defaults=config.section("vision"))
    report["template_list"] = lib.names()
    report["template_count"] = len(lib)
    prefixes: dict[str, int] = {}
    for name in lib.names():
        key = name.split(":", 1)[0] if ":" in name else name
        prefixes[key] = prefixes.get(key, 0) + 1
    report["by_prefix"] = prefixes
    print(json.dumps(report, indent=2))
    return 0 if lib else 1


def match_report(config, path: Path) -> int:
    lib = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                          defaults=config.section("vision"))
    eng = VisionEngine(lib, config.section("vision"))
    img = decode_png(path.read_bytes())
    out = []
    for name in lib.names():
        for det in eng.detect(img, name):
            out.append({"template": name, "conf": round(det.confidence, 3),
                        "box": det.box.as_dict()})
    print(json.dumps({"file": str(path), "templates": len(lib), "detections": out}, indent=2))
    return 0


def grid_calibration(config, region: Box, cell: int, name: str, settle: float,
                     outdir: Path) -> int:
    """Tap every cell centre once; record before/after frames and the diff score.

    Nothing is interpreted automatically — it produces evidence a human (or the
    next phase) can turn into anchors/recipes. Safe by default: taps inside the
    profile's `forbidden` boxes are skipped.
    """
    prof_path = config.resolve_path(config.get("vision.profile_path"))
    profile = LayoutProfile.load(prof_path) if prof_path.exists() else LayoutProfile()
    w, h = screen_size()
    outdir.mkdir(parents=True, exist_ok=True)
    records = []
    xs = list(range(region.x + cell // 2, region.x + region.w, cell))
    ys = list(range(region.y + cell // 2, region.y + region.h, cell))
    print(f"grid {len(xs)}x{len(ys)} = {len(xs) * len(ys)} taps in {region.as_dict()}")
    for j, y in enumerate(ys):
        for i, x in enumerate(xs):
            if profile.forbidden and profile.is_forbidden(x, y, w, h):
                print(f"  skip ({x},{y}) forbidden region")
                continue
            before = adb("exec-out", "screencap", "-p")
            tap(x, y, settle)
            after = adb("exec-out", "screencap", "-p")
            (outdir / f"{name}_{j:02d}_{i:02d}_before.png").write_bytes(before)
            (outdir / f"{name}_{j:02d}_{i:02d}_after.png").write_bytes(after)
            diff = float(np.abs(
                cv2.resize(cv2.cvtColor(decode_png(before), cv2.COLOR_BGR2GRAY), (160, 90)).astype(np.int16)
                - cv2.resize(cv2.cvtColor(decode_png(after), cv2.COLOR_BGR2GRAY), (160, 90)).astype(np.int16)
            ).mean())
            records.append({"x": x, "y": y, "diff": round(diff, 3)})
            print(f"  tap ({x:4d},{y:4d}) diff={diff:6.2f}")
    idx = outdir / f"{name}_grid.json"
    idx.write_text(json.dumps({"region": region.as_dict(), "cell": cell,
                               "screen": [w, h], "taps": records}, indent=2))
    print(f"grid evidence -> {idx}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Calibrate from real device screenshots")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--grab", default=None, help="capture current screen to this path")
    ap.add_argument("--doctor", action="store_true")
    ap.add_argument("--match", default=None, help="run detector on a screenshot and print hits")
    ap.add_argument("--grid", nargs=4, type=int, metavar=("X", "Y", "W", "H"))
    ap.add_argument("--cell", type=int, default=120)
    ap.add_argument("--name", default="tapgrid")
    ap.add_argument("--settle", type=float, default=1.2)
    ap.add_argument("--outdir", default="logs/calib")
    args = ap.parse_args(argv)

    config = load_config(args.config if Path(args.config).exists() else None)
    if args.doctor:
        return doctor(config)
    if args.match:
        return match_report(config, Path(args.match))
    if args.grab:
        grab(Path(args.grab))
        return 0
    if args.grid:
        region = Box(*args.grid)
        return grid_calibration(config, region, args.cell, args.name, args.settle, Path(args.outdir))
    # default: capture the current screen into logs/capture with a timestamp
    return 0 if grab(Path("logs/capture") / f"grab-{time.strftime('%H%M%S')}.png") else 1


if __name__ == "__main__":
    raise SystemExit(main())
