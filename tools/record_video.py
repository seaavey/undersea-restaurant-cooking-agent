"""Record a bounded, ticket-safe gameplay session to MP4.

    python tools/record_video.py --seconds 23 --fps 8 --out logs/capture/clip.mp4
    python tools/record_video.py --seconds 23 --dry-run     # record only, never tap

Design notes
------------
* Frames are captured with `adb exec-out screencap -p` (PNG, no root) because
  that is the path the rest of the bot already uses. Each capture costs
  0.4-1.3 s on this device, so the achievable rate is ~1-3 fps, not 30. The MP4
  is written at `--fps` anyway so it plays back at a sane speed, and the real
  capture timestamps are stored in a sidecar JSON.
* The session is bounded by TicketGuard: tap Mulai once, capture for
  `--seconds`, then force-stop so the ticket survives.
* No taps inside the minigame unless `--allow-taps` is passed (not implemented
  yet on purpose - this tool is for observation only).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.adb_controller import AdbController
from core.config import load_config
from core.screen_capture import decode_png
from core.ticket_guard import TicketGuard


class VideoWriter:
    """Write BGR frames to an H.264 MP4 at a fixed nominal frame rate."""

    def __init__(self, path: Path, fps: float, size: tuple[int, int]):
        self.path = path
        self.fps = fps
        self.size = size                     # (width, height)
        path.parent.mkdir(parents=True, exist_ok=True)
        # -movflags +faststart puts the moov atom first and -flush_packets keeps
        # data on disk as frames arrive. Without this, killing the recorder (or
        # any crash) leaves a file with no moov atom at the end, which ffmpeg
        # and ffprobe refuse to open at all.
        self._proc = subprocess.Popen(
            ["ffmpeg", "-y", "-loglevel", "error",
             "-f", "rawvideo", "-pix_fmt", "bgr24",
             "-s", f"{size[0]}x{size[1]}", "-r", str(fps), "-i", "-",
             "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart",
             "-flush_packets", "1", str(path)],
            stdin=subprocess.PIPE)

    def write(self, frame: np.ndarray) -> None:
        if frame.shape[1] != self.size[0] or frame.shape[0] != self.size[1]:
            frame = cv2.resize(frame, self.size, interpolation=cv2.INTER_AREA)
        self._proc.stdin.write(frame.astype(np.uint8).tobytes())

    def close(self) -> None:
        if self._proc.stdin:
            try:
                self._proc.stdin.close()
            except (BrokenPipeError, ValueError):
                pass
        self._proc.wait(timeout=120)

    def abort(self) -> None:
        """Stop without a graceful trailer; the file stays readable thanks to faststart."""
        try:
            self._proc.terminate()
        except ProcessLookupError:
            pass
        self._proc.wait(timeout=30)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ticket-safe bounded gameplay recording")
    ap.add_argument("--seconds", type=float, default=23.0)
    ap.add_argument("--fps", type=float, default=8.0, help="nominal output frame rate")
    ap.add_argument("--out", default="logs/capture/clip.mp4")
    ap.add_argument("--dry-run", action="store_true", help="record screen without tapping Mulai")
    ap.add_argument("--no-tap", action="store_true",
                    help="do not tap Mulai at all; record whatever is on screen")
    ap.add_argument("--bounds", default="passive", choices=("passive", "kill"),
                    help="passive: record for --seconds and NEVER force-stop the game "
                         "(default, the user forbids force-close). "
                         "kill: legacy ticket-saver, force-stops at the deadline.")
    args = ap.parse_args(argv)

    config = load_config("config.yaml" if Path("config.yaml").exists() else None)
    controller = AdbController(serial=config.get("device.serial"))
    guard = TicketGuard(adb=controller, logger=lambda m: print("  ", m, flush=True),
                        kill_enabled=(args.bounds == "kill"))
    out = Path(args.out)

    frames: list[dict] = []
    writer: VideoWriter | None = None

    def grab(deadline: float | None) -> bool:
        nonlocal writer
        t0 = time.monotonic()
        png = controller.screencap_png()
        img = decode_png(png)
        if writer is None:
            h, w = img.shape[:2]
            if w % 2:                        # H.264 yuv420p needs even dimensions
                w -= 1
            if h % 2:
                h -= 1
            writer = VideoWriter(out, args.fps, (w, h))
        writer.write(img)
        frames.append({"t": round(time.monotonic() - t_start, 3),
                       "size": [img.shape[1], img.shape[0]],
                       "capture_seconds": round(time.monotonic() - t0, 3)})
        return True

    t_start = time.monotonic()
    if args.dry_run:
        print("dry-run: recording without tapping")
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            grab(None)
        if writer:
            writer.close()
        sidecar = out.with_suffix(".frames.json")
        sidecar.write_text(json.dumps({"frames": frames, "dry_run": True}, indent=2))
        print(f"captured {len(frames)} frames -> {out} (+ {sidecar.name})")
        return 0

    def one(deadline: float) -> None:
        grab(deadline)

    def body(deadline: float) -> None:
        # poll_until calls the body with `deadline=`, so the body must accept it.
        guard.poll_until(deadline, one, poll=0.0)

    before = guard.read_ticket()
    print(f"ticket before: {before.as_dict()}")
    if before.known and before.count == 0 and not args.no_tap:
        print("no tickets — aborting")
        return 3

    if args.bounds == "passive":
        # Start the session, record for the window, then STOP RECORDING ONLY.
        # The game keeps running exactly where the user left it.
        result = guard.start_passive(body, max_seconds=args.seconds)
    if writer:
        writer.close()
    sidecar = out.with_suffix(".frames.json")
    sidecar.write_text(json.dumps(
        {"frames": frames, "session": result.as_dict()}, indent=2))
    real_fps = len(frames) / max(0.1, frames[-1]["t"] if frames else 1)
    print(f"captured {len(frames)} frames in {result.body_seconds:.1f}s "
          f"(real {real_fps:.1f} fps) -> {out}")
    print(json.dumps(result.as_dict()["events"], indent=2))
    print(f"ticket {before.count} -> "
          f"{result.ticket_after.count if result.ticket_after else 'unknown (lobby not reached)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
