"""Read fryer state from basket pixels — evidence-first, fail-closed.

Derived from a manual cooking session (logs/state_evidence_fryer.md): two
independent cycles showed the same encoding, so the *location* and the
*transition shape* are measured facts, not guesses.

What this reader deliberately does NOT do:

* it never reports `ready` from colour. Golden colour appears ~0.4 s after the
  food enters and then stays flat until the player lifts it, so colour cannot
  separate "finished" from "still frying". Only the underlying game event can,
  and that has to come from a separate signal.
* it never guesses a basket box for an uncalibrated station.

States returned, with the evidence that produced them:

    idle      both baskets sit on the empty baseline for the required window
    occupied  at least one basket holds something (food is in the oil)
    unknown   not enough consecutive frames to claim either

There is deliberately no `cooking` and no `ready`: see the module docstring
constraint above. Collection is visible as an `occupied -> idle` transition,
which is a fact about pixels, not an inference about the game state.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

# Measured on real 1612x720 frames (rec-20261122-132141). Do not extend these
# boxes to cover parts of the machine that were never observed.
FRYER_BASKETS: dict[str, tuple[int, int, int, int]] = {
    "left": (360, 505, 455, 585),
    "right": (460, 505, 555, 585),
}

# Empty-basket baselines (BGR means) measured over 70 frames where both baskets
# were verifiably empty (rec-20261122-132141, 78-92 s). The first attempt took
# these from a filled frame and inverted every reading — always derive a
# baseline from a window the recording proves is the state you mean.
EMPTY_BASELINE = {
    "left": (81.9, 179.2, 231.3),
    "right": (80.9, 185.4, 237.9),
}
# Filled baselines, 22 frames at 94.4-98.8 s. Separation is 8.6 (left) and
# 7.9 (right) in Euclidean BGR distance against per-frame noise of well under 1.
FILLED_REFERENCE = {
    "left": (81.6, 171.5, 227.5),
    "right": (81.5, 178.2, 234.6),
}

# Separation measured over the recording: empty baskets sit at 2.35 median
# (p95 3.7), filled baskets at 7.9-8.7 median (p95 8.84). 5.5 is the midpoint —
# far above empty noise and far below any filled reading.
FILL_DELTA = 5.5
STATIC_DELTA = 1.0      # drift below this with food present == not changing


@dataclass
class BasketReading:
    basket: str
    mean_bgr: tuple[float, float, float]
    filled: bool
    delta_from_empty: float


@dataclass
class FryerReading:
    baskets: dict[str, BasketReading]
    state: str = "unknown"
    evidence: list[str] = field(default_factory=list)

    @property
    def any_filled(self) -> bool:
        return any(b.filled for b in self.baskets.values())


def _mean_bgr(img: np.ndarray, box: tuple[int, int, int, int]) -> tuple[float, float, float]:
    x1, y1, x2, y2 = box
    patch = img[y1:y2, x1:x2].astype(np.float32)
    return (float(patch[:, :, 0].mean()), float(patch[:, :, 1].mean()),
            float(patch[:, :, 2].mean()))


def read_baskets(img: np.ndarray) -> FryerReading:
    readings: dict[str, BasketReading] = {}
    for name, box in FRYER_BASKETS.items():
        mean = _mean_bgr(img, box)
        base = EMPTY_BASELINE[name]
        delta = float(np.linalg.norm(np.array(mean) - np.array(base)))
        readings[name] = BasketReading(name, (round(mean[0], 1), round(mean[1], 1),
                                              round(mean[2], 1)),
                                       delta >= FILL_DELTA, round(delta, 2))
    return FryerReading(readings)


def classify(history: list[FryerReading], idle_frames: int = 3) -> FryerReading:
    """Classify from the last `history` readings (oldest first).

    `history` must be consecutive frames from one recording; timestamps are the
    caller's business because only the state is derived here.

    `idle` needs `idle_frames` consecutive empty frames, not one: the moment
    between an empty reading and the drop-in is an animation frame, and calling
    that `idle` would produce phantom transitions on every collection.
    """
    if not history:
        return FryerReading({}, "unknown", ["no frames"])
    last = history[-1]
    evidence: list[str] = []
    need = max(1, idle_frames)
    window = history[-need:]

    if not last.any_filled:
        if len(window) >= need and all(not r.any_filled for r in window):
            evidence.append(f"{len(window)} consecutive frames on the empty baseline")
            return FryerReading(last.baskets, "idle", evidence)
        evidence.append(f"empty now but only {len(window)} frame(s) of quiet "
                        f"(need {need})")
        return FryerReading(last.baskets, "unknown", evidence)

    # Food present. Measured on the recording: once the food has dropped in, the
    # basket means are flat to +-0.6 for the whole cook (raw and golden both
    # read the same), so no pixel statistic separates "frying" from "finished".
    # Reporting `cooking` here would be an assumption dressed as a measurement.
    # (Occupancy is the whole claim; nothing below depends on a cook timer.)
    evidence.append("food present in " +
                    ", ".join(sorted(n for n, b in last.baskets.items() if b.filled)) +
                    " — occupancy only; pixels cannot tell frying from finished")
    return FryerReading(last.baskets, "occupied", evidence)
