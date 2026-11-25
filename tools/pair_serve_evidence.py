"""Pair each SERVE_CUSTOMER action with the frames an annotator must compare.

The point is to make human labelling cheap and honest. For every serve action this
writes one work item naming:

  * the action (round, customer, item, ts, index);
  * the BEFORE frame — the last frame captured at or before the action was decided;
  * the AFTER frame — the first frame captured at or after the action's dispatch;
  * the per-customer deltas the agent itself computed, so the annotator can see
    what the machine claimed *before* deciding, which is the whole point of a
    blinding-free but explicit comparison.

Nothing here invents a label: the `label` field of every work item is emitted as
`unscored`, and `tools/evaluate_serve_labels.py` refuses to treat `unscored` as a
result.

Usage::

    # from a recording (frames.jsonl has presentation timestamps)
    .venv/bin/python tools/pair_serve_evidence.py \\
        --frames logs/recordings/rec-.../frames.jsonl \\
        --events logs/rounds/play_round_events-....jsonl \\
        --out logs/labels/workitems.jsonl

    # from screenshots already on disk (logs/capture/navigator/<stamp>/)
    .venv/bin/python tools/pair_serve_evidence.py --screenshots DIR --out workitems.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from bisect import bisect_left
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.serve_annotation import SCHEMA  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

#: A before/after pair is evidence about one serve only if the frames are close
#: enough to bracket it. Measured over the saved capture sessions, the screenshot
#: path yields pairs spanning a whole round (~126 s), where a card disappearing
#: cannot be attributed to any one action. Two seconds is generous for a gesture
#: plus its settle (measured settle 0.35 s, serve 0.25 s, verify recapture ~0.5 s).
ACTION_WINDOW_SECONDS = 2.0


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def frames_from_recording(path: Path) -> list[tuple[float, str]]:
    """(timestamp, image path) from a recording's frames.jsonl."""
    base = path.parent
    out: list[tuple[float, str]] = []
    for rec in load_jsonl(path):
        ts = rec.get("timestamp", rec.get("wall_time"))
        if not isinstance(ts, (int, float)):
            continue
        rel = rec.get("file")
        if not rel:
            continue
        candidate = base / rel
        out.append((float(ts), str(candidate) if candidate.exists() else str(rel)))
    out.sort(key=lambda t: t[0])
    return out


def frames_from_screenshots(directory: Path) -> list[tuple[float, str]]:
    """(mtime, path) for a flat screenshot directory, in name order."""
    out = []
    for p in sorted(directory.glob("*.png")):
        out.append((p.stat().st_mtime, str(p)))
    out.sort(key=lambda t: t[0])
    return out


def serve_actions(events: list[dict[str, Any]], round_name: str) -> list[dict[str, Any]]:
    """Every SERVE_CUSTOMER target in one events file, with its own timestamp."""
    out: list[dict[str, Any]] = []
    index = 0
    for ev in events:
        if ev.get("kind") != "action":
            continue
        result = ev.get("result") or {}
        action = result.get("action") or {}
        if action.get("type") != "SERVE_CUSTOMER":
            index += 1
            continue
        serves = (action.get("params") or {}).get("serves") or []
        targets = ([(s.get("customer"), s.get("item")) for s in serves if s.get("customer")]
                   if serves else [(action.get("customer"), action.get("item"))])
        for customer, item in targets:
            if not customer:
                continue
            out.append({
                "round": round_name,
                "customer": customer,
                "item": item,
                "action_index": index,
                "action_ts": float(ev.get("ts") or 0.0),
                "dispatched": result.get("dispatched"),
                "agent_ok": result.get("ok"),
                "verify_seconds": result.get("verify_seconds"),
                "deltas": result.get("deltas"),
            })
        index += 1
    return out


def pair(action: dict[str, Any], frames: list[tuple[float, str]]) -> dict[str, Any]:
    """Pick the before/after frames around one action's timestamp."""
    if not frames:
        return {**action, "before_frame": None, "after_frame": None,
                "pairing": "no frames available"}
    times = [t for t, _ in frames]
    ts = action.get("action_ts") or 0.0
    i = bisect_left(times, ts)
    before = frames[max(0, i - 1)] if i > 0 else None
    after = frames[min(len(frames) - 1, i)] if i < len(frames) else None
    if before is None and after is not None:
        before = after
    if after is None and before is not None:
        after = before
    return {
        **action,
        "before_frame": before[1] if before else None,
        "before_ts": before[0] if before else None,
        "after_frame": after[1] if after else None,
        "after_ts": after[0] if after else None,
        "gap_seconds": round((after[0] - before[0]), 3) if before and after else None,
        "pairing": "nearest frames around the action timestamp",
    }


def work_item(pairing: dict[str, Any]) -> dict[str, Any]:
    """The annotation container: every field except `label` is filled in."""
    return {
        "schema": SCHEMA,
        "round": pairing["round"],
        "customer": pairing["customer"],
        "item": pairing.get("item"),
        "action_index": pairing.get("action_index"),
        "action_ts": pairing.get("action_ts"),
        "label": "unscored",
        "evidence_frames": [],
        "annotator": "",
        "notes": "",
        "game_reported": None,
        # --- evidence the annotator should look at, and what the agent claimed
        "before_frame": pairing.get("before_frame"),
        "after_frame": pairing.get("after_frame"),
        "gap_seconds": pairing.get("gap_seconds"),
        "agent_ok": pairing.get("agent_ok"),
        "agent_deltas": pairing.get("deltas"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--frames", help="recording frames.jsonl")
    ap.add_argument("--screenshots", help="flat directory of PNGs")
    ap.add_argument("--events", required=True, help="round events.jsonl")
    ap.add_argument("--round", default="", help="round name (default: events filename)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    events_path = Path(args.events)
    if not events_path.is_absolute():
        events_path = ROOT / events_path
    events = load_jsonl(events_path)
    if not events:
        print(f"no events in {events_path}", file=sys.stderr)
        return 2

    if args.frames:
        fpath = Path(args.frames)
        if not fpath.is_absolute():
            fpath = ROOT / fpath
        frames = frames_from_recording(fpath)
    elif args.screenshots:
        dpath = Path(args.screenshots)
        if not dpath.is_absolute():
            dpath = ROOT / dpath
        frames = frames_from_screenshots(dpath)
    else:
        frames = []

    round_name = args.round or events_path.stem
    actions = serve_actions(events, round_name)
    items = [work_item(pair(action, frames)) for action in actions]

    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps(item, separators=(",", ":")) + "\n")

    paired = sum(1 for i in items if i.get("before_frame") and i.get("after_frame"))
    print(f"round      : {round_name}")
    print(f"frames     : {len(frames)}")
    print(f"serve items: {len(items)}  ({paired} with a before/after pair)")
    print(f"labelled   : 0  (every item is 'unscored' until a human decides)")
    print(f"out        : {out}")
    if items and not frames:
        print("\nNOTE: no frames were supplied, so no item carries a frame pair.")
        print("      Run again with --frames or --screenshots to make the items usable.")

    # A pair is only evidence about a *serve* if the two frames bracket that serve.
    # The screenshot path can only offer whole-stage snapshots (TAP_MULAI ...
    # CONFIRM_ROUND_END), which bracket an entire round: a card that disappeared
    # somewhere in those 126 seconds says nothing about one specific action. Emitting
    # 52 such items invites a human to "score" them, and 52 unscoreable items are
    # worse than zero because they look like a dataset.
    gaps: list[float] = [float(g) for i in items
                         if (g := i.get("gap_seconds")) is not None]
    if gaps:
        worst = max(gaps)
        narrow = sum(1 for g in gaps if g <= ACTION_WINDOW_SECONDS)
        print(f"\nevidence windows: {narrow}/{len(gaps)} items bracket their action "
              f"within {ACTION_WINDOW_SECONDS:.0f}s (max gap {worst:.1f}s)")
        if narrow == 0:
            distinct_before = len({i.get("before_frame") for i in items})
            distinct_after = len({i.get("after_frame") for i in items})
            print("  NOT ACTION-LEVEL EVIDENCE. Every item's 'before' and 'after' come")
            print("  from the same whole-round snapshot pair "
                  f"({distinct_before} distinct before, {distinct_after} distinct after "
                  f"frame for {len(items)} items).")
            print("  A card that vanished anywhere in that window cannot be attributed to")
            print("  one action, so these items cannot be scored honestly.")
            print("  Fix: record a session so --frames provides per-tick frames")
            print("       (.venv/bin/python tools/record_session.py --fps 2), then re-run")
            print("       this tool with --frames. See docs/serve-annotation.md.")
            print(f"  Wrote the file anyway so the gap is inspectable, but treat it as")
            print("  ABSENT GROUND TRUTH, not as 52 annotations awaiting labels.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
