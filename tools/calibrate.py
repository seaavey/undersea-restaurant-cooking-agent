"""Interactive calibration: draw ROIs, harvest templates, save a layout profile.

Usage (laptop, scrcpy window open or a saved screenshot):

    python tools/calibrate.py --screenshot shot.png
    python tools/calibrate.py --live                 # grab one frame over ADB
    python tools/calibrate.py --screenshot a.png --screenshot b.png   # multi-frame

Controls (OpenCV window):
    drag LMB      draw ROI box  (then pick its name in the terminal prompt)
    t             template mode: draw a box, type the template name
                  (use prefixes: customer, order:<item>, station:<id>,
                   ingredient:<name>, product:<item>, misc:<name>)
    1..9          preselect ROI name from the numbered list before drawing
    s             save profile + templates
    r             reset current session
    q / ESC       quit (asks to save)

Everything written is derived from the images you provide: no coordinates or
recipe knowledge are hardcoded in the project.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2

from core.config import load_config
from core.layout_profile import ROI_NAMES, LayoutProfile
from core.screen_capture import decode_png, encode_png, image_size
from core.types import Box


class Harvest:
    def __init__(self, image, outdir: Path, template_dir: Path):
        self.orig = image
        self.outdir = outdir
        self.template_dir = template_dir
        self.boxes: list[tuple[str, Box]] = []
        self.templates: list[tuple[str, Box]] = []
        self.forbidden: list[Box] = []
        self.drag_start: tuple[int, int] | None = None
        self.cursor: tuple[int, int] | None = None
        self.mode = "roi"
        self.armed: str | None = None

    # ---------------------------------------------------------------- draw
    def on_mouse(self, event, x, y, flags, param):
        if event == cv2.EVENT_LBUTTONDOWN:
            self.drag_start = (x, y)
        elif event == cv2.EVENT_MOUSEMOVE:
            self.cursor = (x, y)
        elif event == cv2.EVENT_LBUTTONUP and self.drag_start:
            x0, y0 = self.drag_start
            box = Box(min(x0, x), min(y0, y), abs(x - x0), abs(y - y0))
            self.drag_start = None
            if box.w < 4 or box.h < 4:
                print("  box too small, ignored")
                return
            if self.mode == "template":
                name = input(f"  template name for box {box.as_tuple()}: ").strip()
                if name:
                    self.templates.append((name, box))
                    print(f"  + template {name}")
            else:
                name = self.armed or ""
                if not name:
                    print("  ROI names: " + ", ".join(f"{i+1}={n}" for i, n in enumerate(ROI_NAMES)))
                    name = input("  ROI name (empty to skip): ").strip()
                if name:
                    self.boxes.append((name, box))
                    print(f"  + roi {name} = {box.as_dict()}")
                self.armed = None

    def render(self):
        img = self.orig.copy()
        for name, box in self.boxes:
            cv2.rectangle(img, (box.x, box.y), (box.x2, box.y2), (0, 255, 0), 2)
            cv2.putText(img, name, (box.x + 3, box.y + 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1)
        for name, box in self.templates:
            cv2.rectangle(img, (box.x, box.y), (box.x2, box.y2), (255, 200, 0), 2)
            cv2.putText(img, name, (box.x + 3, max(12, box.y - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 200, 0), 1)
        if self.drag_start and self.cursor:
            cv2.rectangle(img, self.drag_start, self.cursor, (0, 0, 255), 1)
        hud = [
            f"mode={self.mode}  rois={len(self.boxes)} templates={len(self.templates)}",
            "drag=box  t=toggle template mode  1-9=arm ROI  s=save  r=reset  q=quit",
        ]
        for i, text in enumerate(hud):
            cv2.putText(img, text, (8, img.shape[0] - 30 + i * 16),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1, cv2.LINE_AA)
        max_w = 1280
        if img.shape[1] > max_w:
            scale = max_w / img.shape[1]
            img = cv2.resize(img, (max_w, int(img.shape[0] * scale)))
        return img

    # ---------------------------------------------------------------- save
    def save(self, profile: LayoutProfile, image_name: str) -> tuple[Path, int]:
        forbidden = list(profile.forbidden) + list(self.forbidden)
        rois: dict[str, Box] = {}
        for name, box in self.boxes:
            if name == "forbidden":
                forbidden.append(box)
            else:
                rois[name] = box
        profile.rois = rois
        profile.forbidden = forbidden
        saved = 0
        for name, box in self.templates:
            safe = name.replace(":", "_").replace("/", "_").replace(" ", "_")
            path = self.template_dir / f"{safe}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            crop = self.orig[box.y:box.y2, box.x:box.x2]
            ok, buf = cv2.imencode(".png", crop)
            if not ok:
                print(f"  ! failed to encode {name}")
                continue
            path.write_bytes(buf.tobytes())
            meta = {
                "name": name,
                "source_image": image_name,
                "source_box": box.as_dict(),
                "threshold": 0.8,
                "scales": [0.9, 1.0, 1.1],
            }
            path.with_suffix(".json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
            saved += 1
        out = profile.save(self.outdir / "default.yaml")
        return out, saved


def grab_live_frame(config) -> tuple[bytes, str]:
    from core.adb_controller import AdbController

    ctrl = AdbController(serial=config.get("device.serial"), adb_path=config.get("device.adb_path", "adb"))
    png = ctrl.screencap_png()
    # keep an untouched copy: it is the reference for cross-resolution scaling
    raw = Path("logs/live_snapshot.png")
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(png)
    return png, str(raw)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Interactive ROI/template calibration")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--screenshot", action="append", default=[],
                    help="screenshot to calibrate on (repeatable; ROIs saved from first)")
    ap.add_argument("--live", action="store_true", help="capture one frame over ADB")
    ap.add_argument("--profile-out", default=None)
    ap.add_argument("--template-dir", default=None)
    ap.add_argument("--headless-report", action="store_true",
                    help="only print current profile status, no GUI")
    args = ap.parse_args(argv)

    config = load_config(args.config if Path(args.config).exists() else None)
    profile_out = Path(args.profile_out or config.get("vision.profile_path"))
    template_dir = Path(args.template_dir or config.get("vision.template_dir"))

    if args.headless_report:
        if profile_out.exists():
            prof = LayoutProfile.load(profile_out)
            print(json.dumps(prof.to_dict(), indent=2))
            print(f"templates: {len(list(template_dir.rglob('*.png'))) if template_dir.exists() else 0}")
        else:
            print(f"no profile at {profile_out}. Run without --headless-report on a screenshot.")
        return 0

    sources = list(args.screenshot)
    if args.live or not sources:
        _, snap = grab_live_frame(config)
        sources = [snap]
        print(f"captured live frame -> {snap}")

    first = sources[0]
    png = Path(first).read_bytes()
    img = decode_png(png)
    h, w = img.shape[:2]
    print(f"calibrating on {first} ({w}x{h})")

    profile = LayoutProfile(name="default", base_width=w, base_height=h,
                            orientation="portrait" if h >= w else "landscape")
    if profile_out.exists():
        try:
            existing = LayoutProfile.load(profile_out)
            if existing.base_width == w and existing.base_height == h:
                profile = existing
                print(f"loaded existing profile with {len(existing.rois)} ROIs")
            else:
                print(f"existing profile is {existing.base_width}x{existing.base_height}; starting fresh")
        except Exception as exc:  # noqa: BLE001
            print(f"could not read existing profile: {exc}")

    harvest = Harvest(img, profile_out.parent, template_dir)
    harvest.boxes = list(profile.rois.items())
    harvest.forbidden = list(profile.forbidden)
    win = "mlbb-cooking calibrate"
    cv2.namedWindow(win, cv2.WINDOW_NORMAL)
    cv2.setMouseCallback(win, harvest.on_mouse)
    idx = 0
    while True:
        cv2.imshow(win, harvest.render())
        key = cv2.waitKey(30) & 0xFF
        if key in (ord("q"), 27):
            if harvest.boxes or harvest.templates:
                save = input("save before quitting? [y/N] ").strip().lower() == "y"
                if save:
                    out, n = harvest.save(profile, Path(first).name)
                    print(f"saved {out} (+{n} templates)")
            break
        if key == ord("t"):
            harvest.mode = "template" if harvest.mode == "roi" else "roi"
            harvest.armed = None
        if key == ord("r"):
            harvest.boxes.clear(); harvest.templates.clear(); harvest.mode = "roi"; harvest.armed = None
        if key == ord("s"):
            out, n = harvest.save(profile, Path(first).name)
            print(f"saved {out} (+{n} templates)")
        if ord("1") <= key <= ord("9"):
            i = key - ord("1")
            if i < len(ROI_NAMES):
                harvest.armed = ROI_NAMES[i]
                harvest.mode = "roi"
                print(f"armed ROI '{harvest.armed}' — drag a box")
    cv2.destroyAllWindows()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
