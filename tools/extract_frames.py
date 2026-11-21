"""Extract frames from a recorded clip with ffmpeg, for CV work.

    python tools/extract_frames.py logs/capture/clip.mp4 --fps 2 --out logs/frames/clip
    python tools/extract_frames.py logs/capture/clip.mp4 --every 5      # every 5th frame
    python tools/extract_frames.py --dry-run                            # verify ffmpeg only

Why ffmpeg: it is already on the machine, handles the colour conversion, and
lets us pull either a time-based rate (`--fps`) or every Nth source frame
(`--every`) without decoding in Python. Output frames are PNG so template
harvesting keeps full fidelity.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def probe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,avg_frame_rate,nb_frames,duration",
         "-show_entries", "format=duration,size", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "ffprobe failed")
    return json.loads(proc.stdout or "{}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="extract frames with ffmpeg")
    ap.add_argument("clip", nargs="?", help="input video")
    ap.add_argument("--fps", type=float, default=None, help="extract at N frames/second")
    ap.add_argument("--every", type=int, default=None, help="extract every Nth frame")
    ap.add_argument("--out", default=None)
    ap.add_argument("--dry-run", action="store_true", help="only check ffmpeg/ffprobe")
    args = ap.parse_args(argv)

    if args.dry_run:
        for tool in ("ffmpeg", "ffprobe"):
            proc = subprocess.run([tool, "-version"], capture_output=True, text=True)
            ok = proc.returncode == 0
            print(f"{tool}: {'ok' if ok else 'MISSING'} {proc.stdout.splitlines()[0] if ok else ''}")
        return 0

    if not args.clip:
        ap.error("clip is required (or use --dry-run)")
    clip = Path(args.clip)
    if not clip.exists():
        print(f"missing clip: {clip}")
        return 2
    meta = probe(clip)
    stream = (meta.get("streams") or [{}])[0]
    print(f"{clip.name}: {stream.get('width')}x{stream.get('height')} "
          f"{stream.get('avg_frame_rate')} fps, nb_frames={stream.get('nb_frames')}, "
          f"duration={meta.get('format', {}).get('duration')}s")

    out_dir = Path(args.out or f"logs/frames/{clip.stem}")
    out_dir.mkdir(parents=True, exist_ok=True)
    vf = []
    if args.every:
        vf.append(f"select=not(mod(n\\,{args.every}))")
        vf.append("setpts=N/TB")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(clip)]
    if args.fps:
        cmd += ["-vf", f"fps={args.fps}"]
    elif vf:
        cmd += ["-vf", ",".join(vf), "-vsync", "vfr"]
    cmd += ["-start_number", "1", str(out_dir / "%04d.png")]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        print(proc.stderr.strip()[:2000])
        return proc.returncode
    frames = sorted(out_dir.glob("*.png"))
    (out_dir / "meta.json").write_text(json.dumps(
        {"clip": str(clip), "probe": meta, "fps": args.fps, "every": args.every,
         "frames": len(frames)}, indent=2))
    print(f"extracted {len(frames)} frames -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
