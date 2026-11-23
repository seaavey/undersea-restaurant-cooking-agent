"""Measure finished-dish sprites (`product:*`) from an existing recording.

The question is narrow on purpose: *does a finished-dish sprite appear on the
counter at all, and where does it sit relative to the basket emptying?* Those are
two different capabilities and only one of them is a picture:

* a sprite visible **while food is still in the basket** could be a readiness cue
  and is the only thing that could make fryer `ready` real
* a sprite that appears **only after the basket empties** confirms a collection —
  useful, but it cannot predict that cooking finished

This tool reports the measurement and a conservative verdict. It never writes
`assets/templates/product_*.png`: the fries sprite lives for 0.4-1.4 s, and a
live ADB capture runs at ~1.3 fps, so a template would mostly miss it. One
session is not enough to set a threshold either.

Everything here is offline. No ADB, no ticket, no tap.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import numpy as np

from core import fryer_state

MATCH_THRESHOLD = 0.85   # a sprite must clear this to count as present
LAG_WINDOW = 2.0         # s. A sprite this close to a basket emptying is tied to it
WINDOW_JOIN = 0.5        # s. Hits closer than this form one visible window
GUARD_BAND = 0.6         # s. Padding around a window that is neither signal nor background
GAMEPLAY_END = 148.4     # s. After this the round is over ("Waktunya pulang kerja!", timer 0)


@dataclass
class Candidate:
    product: str
    box: tuple[int, int, int, int]
    template_time: float
    note: str
    # The basket this dish is cooked in, when the recording proves it. `None`
    # means the link is unproven, and then only `any` basket state is used.
    basket: str | None = None
    # filled in by measurement
    frames: int = 0
    hit_min: float = 0.0
    hit_max: float = 0.0
    miss_max: float = 0.0
    margin: float = 0.0
    # Leave-one-window-out separation: the only number that is not inflated by
    # the template matching its own source frame.
    heldout_min: float | None = None
    heldout_bg_max: float | None = None
    heldout_margin: float | None = None
    windows: list[dict] = field(default_factory=list)
    verdict: str = "insufficient_evidence"
    evidence: list[str] = field(default_factory=list)


def load_recording(recording: Path) -> tuple[list[dict], dict[int, np.ndarray]]:
    """Frames plus their presentation timestamps (never wall clock)."""
    index = [json.loads(line) for line in
             (recording / "frames.jsonl").read_text().splitlines() if line.strip()]
    images: dict[int, np.ndarray] = {}
    for row in index:
        img = cv2.imread(str(recording / row["file"]))
        if img is None:
            raise SystemExit(f"frame {row['file']} unreadable — refusing to measure a gap")
        images[row["index"]] = img
    return index, images


def nearest(index: list[dict], timestamp: float) -> dict:
    return min(index, key=lambda row: abs(row["timestamp"] - timestamp))


def basket_timeline(index: list[dict], images: dict[int, np.ndarray]):
    """Per-frame `FryerReading`, every filled -> empty edge, and the gameplay end.

    Reuses `core.fryer_state` so this tool and the runtime can never disagree
    about what "emptied" means.

    Every edge is kept, including one reversed within a few frames. That is
    deliberate: on this recording the cycle-2 chicken is lifted out and a fresh
    drumstick dropped in ~0.4 s later, so that basket is empty for only two
    frames. A "must stay empty for N frames" filter deleted that collection and
    made the chicken sprite look unrelated to cooking. An edge followed by a
    refill is reported with `refilled_after_s` instead of being discarded.
    """
    readings = [(row["index"], row["timestamp"], fryer_state.read_baskets(images[row["index"]]))
                for row in index]
    edges: list[dict] = []
    for name in fryer_state.FRYER_BASKETS:
        for pos, (prev, cur) in enumerate(zip(readings, readings[1:])):
            was = prev[2].baskets[name].filled
            now = cur[2].baskets[name].filled
            if not (was and not now):
                continue
            refill = next((r[1] for r in readings[pos + 1:] if r[2].baskets[name].filled), None)
            edges.append({
                "basket": name,
                "t": round(cur[1], 2),
                "refilled_after_s": None if refill is None else round(refill - cur[1], 2),
            })
    timeline = {i: reading for i, _, reading in readings}
    return timeline, edges


def measure(cand: Candidate, index: list[dict], images: dict[int, np.ndarray],
            edges: list[dict], timeline: dict[int, fryer_state.FryerReading]) -> Candidate:
    src = nearest(index, cand.template_time)
    x1, y1, x2, y2 = cand.box
    template = images[src["index"]][y1:y2, x1:x2]
    if template.size == 0:
        cand.evidence.append(f"empty template crop at {cand.box}")
        return cand

    # Score the fixed slot only. A full-frame search reports the best match
    # anywhere on screen and would silently "find" the sprite in another slot.
    scores = []
    for row in index:
        patch = images[row["index"]][y1:y2, x1:x2]
        scores.append((row["timestamp"], float(
            cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)[0, 0])))

    # The template frame scores 1.0 against itself, so scoring the whole
    # recording and calling the top slice "present" measures nothing. The honest
    # procedure is leave-one-out: for each appearance window, cut the template
    # from a DIFFERENT window and score this one. Only those held-out scores are
    # reported as the detection's own separation.
    windows: list[list[float]] = []
    for t, s in scores:
        if s < MATCH_THRESHOLD:
            continue
        if windows and t - windows[-1][1] <= WINDOW_JOIN:
            windows[-1][1] = t
        else:
            windows.append([t, t])

    present = [(t, s) for t, s in scores if s >= MATCH_THRESHOLD]
    absent = [s for t, s in scores if s < MATCH_THRESHOLD]
    if not present:
        cand.evidence.append(f"never reached {MATCH_THRESHOLD} at this slot "
                             f"(best {max(s for _, s in scores):.3f})")
        return cand

    cand.frames = len(present)
    cand.hit_min = min(s for _, s in present)
    cand.hit_max = max(s for _, s in present)
    cand.miss_max = max(absent) if absent else 0.0
    cand.margin = round(cand.hit_min - cand.miss_max, 3)

    # Leave-one-window-out separation. `cand.margin` above is inflated by
    # self-matching and must not be quoted as the detector's separation.
    #
    # `GUARD_BAND` matters: a hard threshold fragments one continuous appearance
    # into several windows (the sprite animates, so a few frames dip under 0.85),
    # and without a guard band those dips get scored as "background". That is what
    # produced a spurious negative margin on the first attempt.
    if len(windows) >= 2:
        held_min, bg_max = 1.0, 0.0
        for k, (ws, we) in enumerate(windows):
            other = windows[(k + 1) % len(windows)]
            src2 = nearest(index, (other[0] + other[1]) / 2.0)
            tpl2 = images[src2["index"]][y1:y2, x1:x2]
            for row in index:
                s2 = float(cv2.matchTemplate(
                    images[row["index"]][y1:y2, x1:x2], tpl2, cv2.TM_CCOEFF_NORMED)[0, 0])
                t = row["timestamp"]
                near_window = any(a - GUARD_BAND <= t <= b + GUARD_BAND for a, b in windows)
                if ws <= t <= we:
                    held_min = min(held_min, s2)
                elif not near_window:
                    bg_max = max(bg_max, s2)
        cand.heldout_min = round(held_min, 3)
        cand.heldout_bg_max = round(bg_max, 3)
        cand.heldout_margin = round(held_min - bg_max, 3)

    edge_times = sorted({e["t"] for e in edges
                         if cand.basket is None or e["basket"] == cand.basket})
    for start, end in windows:
        prior = [timeline[r["index"]] for r in index
                 if start - 2.0 <= r["timestamp"] < start]
        if cand.basket is not None:
            # Only the basket this dish actually cooks in counts. Using "any
            # basket" made the fries slot look like it opened during a cook while
            # the *chicken* basket was the one holding food.
            filled = lambda reading: reading.baskets[cand.basket].filled  # noqa: E731
        else:
            filled = lambda reading: reading.any_filled  # noqa: E731
        nearest_edge = min(edge_times, key=lambda t: abs(t - start), default=None)
        cand.windows.append({
            "start": round(start, 2),
            "end": round(end, 2),
            "duration_s": round(end - start, 2),
            "filled_at_start": bool(prior) and filled(prior[-1]),
            "edge_delta_s": None if nearest_edge is None else round(start - nearest_edge, 2),
            # Past GAMEPLAY_END the summary overlay repaints the counter, so a
            # window there is a UI artefact, not a dish.
            "after_gameplay_end": start >= GAMEPLAY_END,
        })

    cand.evidence.append(
        f"{cand.frames} frame(s) at or above {MATCH_THRESHOLD}: "
        f"score {cand.hit_min:.3f}-{cand.hit_max:.3f}, best non-hit {cand.miss_max:.3f}")
    cand.evidence.append(f"{len(cand.windows)} visible window(s)")
    if cand.heldout_margin is not None:
        cand.evidence.append(
            f"leave-one-window-out separation: held-out min {cand.heldout_min:.3f} vs "
            f"background max {cand.heldout_bg_max:.3f} (margin {cand.heldout_margin:+.3f})"
            + ("" if cand.heldout_margin > 0 else
               " — NEGATIVE: the sprite is not separable from background across its own "
               "appearances, so `margin` above is a self-match artefact"))

    # A readiness cue must be visible while food is still in the basket and must
    # not be explained by a collection. Only then could it mean "done cooking".
    def unexplained(w: dict) -> bool:
        delta = w["edge_delta_s"]
        return delta is None or abs(delta) > LAG_WINDOW

    readies = [w for w in cand.windows
               if w["filled_at_start"] and unexplained(w) and not w["after_gameplay_end"]]
    tied = [w for w in cand.windows
            if w["edge_delta_s"] is not None and abs(w["edge_delta_s"]) <= LAG_WINDOW
            and not w["after_gameplay_end"]]
    at_end = [w for w in cand.windows if w["after_gameplay_end"]]

    if at_end:
        cand.evidence.append(f"{len(at_end)} window(s) fall after the round ended "
                             f"({GAMEPLAY_END} s) and are excluded from the verdict")

    if cand.windows and len(at_end) == len(cand.windows):
        cand.verdict = "end_of_session_artifact"
        cand.evidence.append("every window falls after the round ended — no product claim "
                             "is possible from this")
    elif readies:
        cand.verdict = "possible_readiness_cue"
        cand.evidence.append(
            f"{len(readies)} window(s) open while the cooking basket still held food and are not "
            "explained by a collection. Promising, but one session cannot promote `ready` — "
            "repeat with a second recording showing the same slot")
    elif tied and len(tied) == len([w for w in cand.windows if not w["after_gameplay_end"]]):
        late = all(w["edge_delta_s"] > 0 for w in tied)
        if cand.heldout_margin is not None and cand.heldout_margin <= 0:
            # The timing pattern is collection-locked, but the pixels do not
            # separate this sprite from background when the template comes from a
            # different appearance. Say so rather than reporting a clean verdict.
            cand.verdict = "collection_locked_but_not_separable"
            cand.evidence.append(
                f"timing is collection-locked ({LAG_WINDOW} s window, "
                + ("always after" if late else "around") +
                " the basket emptying), but leave-one-window-out scoring is negative — this "
                "is not a usable detector yet, only a position+timing finding")
        else:
            cand.verdict = "collection_confirmation"
            cand.evidence.append(
                f"every in-game window opens within {LAG_WINDOW} s of a basket emptying"
                + (" and always after it" if late else "")
                + " — this confirms a collection happened; it cannot predict readiness")
    else:
        cand.verdict = "unrelated_to_cooking"
        cand.evidence.append("windows match neither a filled cook nor a collection")
    return cand


def main() -> int:
    recording = Path(sys.argv[1] if len(sys.argv) > 1
                     else "logs/recordings/rec-20261122-132141")
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "logs/product_harvest.json")
    if not (recording / "frames.jsonl").exists():
        print(f"no frames.jsonl under {recording}")
        return 2

    index, images = load_recording(recording)
    print(f"recording: {recording}")
    print(f"  {len(index)} frames, {index[0]['timestamp']:.2f}-{index[-1]['timestamp']:.2f} s")

    timeline, edges = basket_timeline(index, images)
    print("  basket filled -> empty edges (refilled_after = how soon food was back):")
    for e in edges:
        print(f"    {e['basket']:5s} t={e['t']:7.2f}  refilled_after={e['refilled_after_s']}")

    # Boxes and template times measured from the frames, not assumed. Each
    # template_time picks a frame in which the sprite is visibly present.
    # `basket` is set only where the dish-to-basket link was observed in this
    # same session (chicken -> left, fries -> right, see docs/state_evidence_fryer.md);
    # an unproven link stays None so the verdict never borrows another basket's state.
    cands = [
        Candidate("product:fries", (496, 342, 585, 412), 127.14,
                  "red/white carton of golden fries on the counter above the fryer",
                  basket="right"),
        Candidate("product:chicken", (389, 400, 471, 460), 120.0,
                  "golden food item appearing in the slot left of the fryer; identity not "
                  "confirmed — may be a cooked drumstick or the refilled chicken tray",
                  basket="left"),
    ]
    cands = [measure(c, index, images, edges, timeline) for c in cands]

    report = {
        "recording": str(recording),
        "frames": len(index),
        "threshold": MATCH_THRESHOLD,
        "basket_edges": edges,
        "products": [asdict(c) for c in cands],
        "runtime_note": "no product:* template is written by this tool; "
                        "read each candidate's verdict and evidence",
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"\ncatalog -> {out}")
    for c in cands:
        print(f"  {c.product:18s} {c.verdict}")
        print(f"      hit {c.hit_min:.3f}-{c.hit_max:.3f} vs non-hit {c.miss_max:.3f} "
              f"(margin {c.margin:+.3f}), {c.frames} frames")
        for w in c.windows:
            print(f"      {w['start']:7.2f} -> {w['end']:7.2f} ({w['duration_s']:5.2f}s) "
                  f"filled_at_start={w['filled_at_start']} "
                  f"edge_delta={w['edge_delta_s']}")
        for line in c.evidence:
            print(f"      - {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
