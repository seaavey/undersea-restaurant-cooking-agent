"""Recording: capture screenshots + device events into a replayable folder.

Layout of a recording:

    logs/recordings/<id>/
        meta.json          # device, resolution, config fingerprint, counts
        frames/000001.png  # screenshots (one per tick)
        frames.jsonl       # one JSON object per frame (ts, size, sha)
        events.jsonl       # taps/swipes we issued (ts, action, chosen by)

Replay never needs ADB: `ReplayCapture` feeds the PNGs back in order and
`tools/replay_session.py` re-runs the full perception->decision pipeline.
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .screen_capture import image_size
from .types import FrameRecord, wall
from .timing import hash_bytes


class Recorder:
    def __init__(self, root: str | Path, name: str | None = None,
                 config_fingerprint: str = "", device: dict[str, Any] | None = None,
                 max_frames: int = 5000):
        self.root = Path(root)
        self.id = name or time.strftime("rec-%Y%m%d-%H%M%S")
        self.dir = self.root / self.id
        self.frames_dir = self.dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self._frames = (self.dir / "frames.jsonl").open("w", encoding="utf-8")
        self._events = (self.dir / "events.jsonl").open("w", encoding="utf-8")
        self.count = 0
        self.max_frames = max_frames
        self.meta: dict[str, Any] = {
            "id": self.id,
            "created_at": wall(),
            "config_fingerprint": config_fingerprint,
            "device": device or {},
            "started_at": time.time(),
        }
        self.closed = False

    def add_frame(self, record: FrameRecord, labels: dict[str, Any] | None = None) -> str | None:
        if self.closed or self.count >= self.max_frames:
            return None
        try:
            png = record.as_png()
        except ValueError:
            return None
        self.count += 1
        name = f"{self.count:06d}.png"
        (self.frames_dir / name).write_bytes(png)
        entry = {
            "index": self.count,
            "file": f"frames/{name}",
            "timestamp": record.timestamp,
            "wall_time": time.time(),
            "width": record.width or (image_size(png)[0]),
            "height": record.height or (image_size(png)[1]),
            "source": record.source,
            "sha": hash_bytes(png),
        }
        if labels:
            entry["labels"] = labels
        self._frames.write(json.dumps(entry) + "\n")
        self._frames.flush()
        return name

    def add_event(self, kind: str, payload: dict[str, Any]) -> None:
        if self.closed:
            return
        self._events.write(json.dumps({"ts": time.time(), "kind": kind, **payload}) + "\n")
        self._events.flush()

    def close(self) -> Path:
        if self.closed:
            return self.dir
        self.meta.update({
            "frames": self.count,
            "finished_at": time.time(),
            "duration": time.time() - float(self.meta.get("started_at", time.time())),
        })
        (self.dir / "meta.json").write_text(json.dumps(self.meta, indent=2), encoding="utf-8")
        self._frames.close()
        self._events.close()
        self.closed = True
        return self.dir


def load_recording(path: str | Path) -> list[FrameRecord]:
    """Load a recording folder into ordered FrameRecords."""
    base = Path(path)
    if base.is_file() and base.suffix == ".jsonl":
        base = base.parent
    frames_file = base / "frames.jsonl"
    if not frames_file.exists():
        raise FileNotFoundError(f"no frames.jsonl in {base}")
    records: list[FrameRecord] = []
    for line in frames_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        data = json.loads(line)
        png = (base / data["file"]).read_bytes()
        w = int(data.get("width") or 0)
        h = int(data.get("height") or 0)
        if not w or not h:
            w, h = image_size(png)
        rec = FrameRecord(
            png=png,
            timestamp=float(data.get("wall_time", data.get("timestamp", 0.0))),
            width=w,
            height=h,
            source="recording",
            meta={"index": data.get("index"), "labels": data.get("labels"), "file": data["file"]},
        )
        records.append(rec)
    return records


def load_events(path: str | Path) -> list[dict[str, Any]]:
    base = Path(path)
    if base.is_dir():
        base = base / "events.jsonl"
    if not base.exists():
        return []
    return [json.loads(line) for line in base.read_text(encoding="utf-8").splitlines() if line.strip()]


class ReplayCapture:
    """Deterministic frame source over a loaded recording."""

    name = "replay"

    def __init__(self, records: list[FrameRecord], loop: bool = False, speed: float = 0.0):
        if not records:
            raise ValueError("recording has zero frames")
        self.records = records
        self.loop = loop
        self.speed = speed
        self.index = 0

    def __len__(self) -> int:
        return len(self.records)

    def capture(self) -> FrameRecord:
        if self.index >= len(self.records):
            if not self.loop:
                raise StopIteration("replay exhausted")
            self.index = 0
        rec = self.records[self.index]
        self.index += 1
        return rec

    def peek(self) -> FrameRecord | None:
        if self.index < len(self.records):
            return self.records[self.index]
        return None

    def reset(self) -> None:
        self.index = 0


@dataclass
class Annotation:
    """Optional ground-truth labels saved next to a recording for tests."""

    frame_index: int
    detections: list[dict[str, Any]] = field(default_factory=list)


def save_annotations(path: str | Path, annotations: Iterable[Annotation]) -> None:
    base = Path(path)
    if base.is_dir() or base.suffix == "":
        base.mkdir(parents=True, exist_ok=True)
        base = base / "labels.jsonl"
    with base.open("w", encoding="utf-8") as f:
        for ann in annotations:
            f.write(json.dumps({"frame_index": ann.frame_index,
                                "detections": ann.detections}) + "\n")


def load_annotations(path: str | Path) -> dict[int, list[dict[str, Any]]]:
    base = Path(path)
    if base.is_dir():
        base = base / "labels.jsonl"
    if not base.exists():
        return {}
    out: dict[int, list[dict[str, Any]]] = {}
    for line in base.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        data = json.loads(line)
        out[int(data["frame_index"])] = data.get("detections", [])
    return out


def prune_recordings(root: str | Path, keep: int = 10) -> list[Path]:
    """Delete the oldest recordings beyond `keep`. Returns removed dirs."""
    base = Path(root)
    if not base.exists():
        return []
    dirs = sorted([d for d in base.iterdir() if d.is_dir()], key=lambda d: d.name)
    removed = []
    for d in dirs[: max(0, len(dirs) - keep)]:
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d)
    return removed
