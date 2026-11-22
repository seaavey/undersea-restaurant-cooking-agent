"""Record gameplay screenshots (and optionally your own taps) for offline work.

    # capture loop over ADB (does not tap anything unless --manual)
    python tools/record_session.py --seconds 60 --fps 2

    # record with UI labels: press keys in the preview window to note what you tap
    python tools/record_session.py --seconds 90 --manual

    # convert an existing video (screen recording) into a recording folder
    python tools/record_session.py --video session.mp4 --fps 2

Recordings land in logs/recordings/<id>/ and can be replayed with
tools/replay_session.py or annotated with tools/label_frames.py.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.adb_controller import AdbController
from core.config import load_config
from core.recorder import Recorder
from core.screen_capture import AdbCapture


def video_frames(path: Path, fps: float, limit: int | None = None):
    import cv2

    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise SystemExit(f"cannot open video {path}")
    src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, int(round(src_fps / max(fps, 0.1))))
    idx = 0
    kept = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if idx % step == 0:
            ok, buf = cv2.imencode(".png", frame)
            if ok:
                yield buf.tobytes()
                kept += 1
                if limit and kept >= limit:
                    break
        idx += 1
    cap.release()


def video_timestamps(path: Path, fps: float) -> list[float]:
    """Presentation timestamps (seconds) of the frames `video_frames` yields."""
    import cv2

    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return []
    src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, int(round(src_fps / max(fps, 0.1))))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    cap.release()
    if total <= 0:
        return []
    return [(idx / src_fps) for idx in range(0, total, step)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Record gameplay frames for offline replay")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--fps", type=float, default=2.0)
    ap.add_argument("--video", default=None, help="import a video file instead of ADB")
    ap.add_argument("--manual", action="store_true",
                    help="show a preview window; SPACE notes 'customer arrived', C clears")
    ap.add_argument("--out", default=None)
    ap.add_argument("--serial", default=None)
    args = ap.parse_args(argv)

    config = load_config(args.config if Path(args.config).exists() else None)
    out_root = Path(args.out or config.get("capture.recording_dir"))
    recorder = Recorder(out_root, config_fingerprint=config.fingerprint())

    if args.video:
        n = 0
        # Real capture timestamps: a 30 fps screen recording must not be stamped
        # with the wall clock of the import, or every temporal measurement
        # (bar movement, state change) becomes meaningless.
        src_ts = video_timestamps(Path(args.video), args.fps)
        for i, png in enumerate(video_frames(Path(args.video), args.fps, int(args.seconds * args.fps))):
            from core.types import FrameRecord

            from core.screen_capture import image_size

            w, h = image_size(png)
            ts = src_ts[i] if i < len(src_ts) else (float(i) / max(args.fps, 0.1))
            recorder.add_frame(FrameRecord(png=png, timestamp=ts, width=w, height=h,
                                           source="video"))
            n += 1
        recorder.meta["source_video"] = {"path": str(args.video), "sampled_fps": args.fps,
                                         "timestamps": "video presentation time, seconds"}
        path = recorder.close()
        print(f"saved {n} frames -> {path}")
        return 0

    ctrl = AdbController(serial=args.serial or config.get("device.serial"))
    info = ctrl.wait_for_device()
    size = ctrl.screen_size()
    recorder.meta["device"] = {"serial": info.serial, "model": info.model, "size": list(size)}
    print(f"recording from {info.serial} ({info.model}) {size[0]}x{size[1]} for {args.seconds}s")

    capture = AdbCapture(controller=ctrl)
    period = 1.0 / max(args.fps, 0.1)
    deadline = time.monotonic() + args.seconds
    labels: dict[str, object] = {}
    preview = None
    if args.manual:
        import cv2

        preview = "record — SPACE=customer arrived  C=clear labels  Q=stop"
        cv2.namedWindow(preview, cv2.WINDOW_NORMAL)
    count = 0
    try:
        while time.monotonic() < deadline:
            t0 = time.monotonic()
            rec = capture.capture()
            recorder.add_frame(rec, labels or None)
            count += 1
            if preview is not None:
                import cv2
                import numpy as np

                img = cv2.imdecode(np.frombuffer(rec.png, np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    txt = f"{count} labels={labels or '{}'}"
                    cv2.putText(img, txt, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
                    cv2.imshow(preview, img)
                key = cv2.waitKey(1) & 0xFF
                if key == ord("q"):
                    break
                if key == 32:
                    labels[f"note_{count}"] = "customer_arrived"
                if key in (ord("c"), ord("C")):
                    labels.clear()
            spent = time.monotonic() - t0
            if period > spent:
                time.sleep(period - spent)
            if count % max(1, int(args.fps * 5)) == 0:
                print(f"  {count} frames, {max(0, deadline - time.monotonic()):.0f}s left")
    except KeyboardInterrupt:
        print("interrupted")
    finally:
        if preview is not None:
            import cv2

            cv2.destroyAllWindows()
        path = recorder.close()
    print(f"saved {count} frames -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
