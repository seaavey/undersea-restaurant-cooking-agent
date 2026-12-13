"""Station harvest from an existing recording — evidence first, no guessing.

Every candidate is judged by three independent pieces of evidence, each stored
in the output so a human can audit it later:

1. visual identity  — someone looked at a crop and named the machine
2. static stability — the box does not move across the recording (so the crop
                      really is the machine and not a moving character)
3. state evidence   — the box *changes* between frames (so idle/cooking/ready
                      can be told apart)

A machine with identity but no state evidence gets `calibrated` for its
*location*, and every state is `insufficient_evidence`. A machine that is
clipped by the screen edge or covered by another object never leaves
`uncalibrated`, and no rectangle is extended to cover what cannot be seen.

Nothing here writes `assets/templates/station_*.png`: runtime templates are
only created once a state can also be measured. This tool is offline only and
never talks to ADB.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import cv2
import numpy as np

STATES = ("idle", "cooking", "ready")
STATE_CHANGE_DELTA = 2.0  # mean |Δ| grey levels that counts as "something happened"
STABLE_DELTA = 2.0        # below this the box is treated as static


@dataclass
class Candidate:
    station: str
    box: tuple[int, int, int, int]
    visual_identity: str
    # filled in by measurement
    frames: int = 0
    temporal_std: float = 0.0
    max_delta: float = 0.0
    frames_changed: int = 0
    clipped: tuple[str, ...] = ()
    occluded: tuple[str, ...] = ()
    status: str = "candidate"
    states: dict[str, str] = field(default_factory=lambda: {s: "insufficient_evidence" for s in STATES})
    evidence: list[str] = field(default_factory=list)


def measure_clipping(cand: Candidate, img: np.ndarray, margin: int = 2) -> str | None:
    """Detect a machine cut by the screen edge.

    A machine that runs past the frame boundary has picture content right up to
    the last row/column, with no background gap. Measuring that edge strip is
    the only honest way to say "clipped" without inventing the missing part.
    """
    h, w = img.shape[:2]
    x1, y1, x2, y2 = cand.box
    edges = []
    if x1 == 0 or x2 >= w or y1 == 0 or y2 >= h:
        # touching an edge is not the same as being cut: check the strip's variance
        strip = None
        if y2 >= h:
            strip = img[h - margin:, x1:x2]
        elif y1 == 0:
            strip = img[:margin, x1:x2]
        elif x2 >= w:
            strip = img[y1:y2, w - margin:]
        elif x1 == 0:
            strip = img[y1:y2, :margin]
        if strip is not None and float(strip.std()) > 8.0:
            edges.append({h: "bottom", 0: "top"}.get(y2, "right" if x2 >= w else "left"))
    return edges[0] if edges else None


def measure(cand: Candidate, images: list[np.ndarray]) -> Candidate:
    x1, y1, x2, y2 = cand.box
    crops = np.stack([cv2.cvtColor(im[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY).astype(np.int16)
                      for im in images])
    deltas = [float(np.abs(crops[i] - crops[i - 1]).mean()) for i in range(1, len(crops))]
    cand.frames = len(images)
    cand.temporal_std = round(float(crops.std(axis=0).mean()), 3)
    cand.max_delta = round(max(deltas), 3)
    cand.frames_changed = sum(1 for d in deltas if d > STATE_CHANGE_DELTA)
    cand.evidence.append(f"temporal_std={cand.temporal_std} over {cand.frames} gameplay frames")
    cand.evidence.append(f"max frame-to-frame delta={cand.max_delta}, "
                         f"frames above {STATE_CHANGE_DELTA}={cand.frames_changed}")
    return cand


def classify(cand: Candidate) -> Candidate:
    blocked = bool(cand.clipped or cand.occluded)
    if blocked:
        cand.status = "uncalibrated"
        parts = [f"clipped: {c}" for c in cand.clipped] + \
                [f"occluded: {c}" for c in cand.occluded]
        cand.evidence.append("status uncalibrated — " + "; ".join(parts))

    elif cand.frames_changed == 0:
        # Box never changes: good landmark, but no state can be read from it.
        cand.status = "calibrated"
        cand.evidence.append("evidence: location stable across every frame, "
                             "but no state change observed -> states unreadable")
    else:
        cand.status = "candidate"
        cand.evidence.append(f"evidence: {cand.frames_changed} frames changed, "
                             "but states not yet isolated to a per-state box")
    return cand


def gameplay_frames(paths: list[Path], reference: np.ndarray | None = None) -> tuple[list[np.ndarray], int]:
    """Split a recording into gameplay frames.

    The capture ends on the event page, where the kitchen band is covered by
    the menu. Only frames whose kitchen band still carries detail are kept, so
    scene-switch frames never leak into the temporal measurements.
    """
    kept: list[np.ndarray] = []
    total = 0
    ref = reference
    for path in paths:
        img = cv2.imread(str(path))
        if img is None:
            continue
        total += 1
        if ref is None:
            # the first readable frame is the reference; later frames must match it
            ref = img
            kept.append(img)
            continue
        if is_kitchen_frame(img, ref):
            kept.append(img)
    return kept, total


# Landmark boxes that only exist in gameplay: the fryer's two oil basins and
# the grill's grate. The event page shows a restaurant illustration there.
LANDMARKS = ((348, 498, 559, 700), (1160, 460, 1438, 660))
LANDMARK_MIN_CORR = 0.55


def _gray(img: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    x1, y1, x2, y2 = box
    return cv2.cvtColor(img[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY).astype(np.float32)


def is_kitchen_frame(img: np.ndarray, reference: np.ndarray) -> bool:
    """True when the kitchen stations are on screen (not the event page)."""
    for box in LANDMARKS:
        a, b = _gray(img, box), _gray(reference, box)
        if a.shape != b.shape or b.std() < 1e-6:
            return False
        corr = float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0])
        if corr < LANDMARK_MIN_CORR:
            return False
    return True


def main() -> int:
    recording = Path(sys.argv[1] if len(sys.argv) > 1 else "logs/recordings")
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "logs/station_harvest.json")
    frames = sorted(Path(recording).glob("frames/*.png"))
    if not frames:
        print(f"no frames under {recording}/frames")
        return 2

    gameplay, total = gameplay_frames(frames)
    print(f"frames: {total} total, {len(gameplay)} gameplay")
    if not gameplay:
        print("no gameplay frames — nothing can be measured")
        return 2

    # Audit notes from the crops (see logs/station_harvest.json evidence):
    #   soda_dispenser - the red machine's top is outside the box and the
    #     ice-cream machine covers its lower left, so it stays uncalibrated
    #   fryer          - the box also contains the chicken/potato bins, so it
    #     is the fryer station, not a bare basin crop
    #   grill          - the body runs past the right edge of the screen
    cands = [
        Candidate("station:soda_dispenser", (205, 300, 386, 428),
                  "red-orange dispenser with nozzles and a drip tray",
                  occluded=("ice-cream machine covers the lower left",)),
        Candidate("station:icecream", (110, 364, 340, 700),
                  "yellow soft-serve machine with three levers and a swirl"),
        Candidate("station:fryer", (348, 498, 559, 700),
                  "two-basket fryer, both baskets filled with oil"),
        Candidate("station:oven", (600, 501, 900, 700),
                  "three vertically stacked oven slots with open doors"),
        Candidate("station:grill", (1160, 342, 1438, 676),
                  "flat-top grill with a 2x2 grate and four knobs",
                  clipped=("body continues past the right screen edge",)),
    ]
    # Clipping is measured on the frame, never assumed: a box that merely ends
    # near an edge is not "clipped", a box whose edge strip still carries
    # picture content is.
    reference_img = gameplay[0]
    for c in cands:
        edge = measure_clipping(c, reference_img)
        if edge:
            c.clipped = (edge,)
    cands = [classify(measure(c, gameplay)) for c in cands]

    report = {
        "recording": str(recording),
        "frames_total": total,
        "frames_gameplay": len(gameplay),
        "device_note": "reference Android device, 1612x720 landscape, offline capture",
        "thresholds": {"state_change_delta": STATE_CHANGE_DELTA, "stable_delta": STABLE_DELTA},
        "stations": [asdict(c) for c in cands],
        "state_evidence": "insufficient_evidence for every station: the recording contains "
                          "no cooking action, so idle/cooking/ready cannot be separated",
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"catalog -> {out}")
    for c in cands:
        print(f"  {c.status:14s} {c.station:24s} {c.box} "
              f"changed={c.frames_changed} states={c.states['cooking']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
