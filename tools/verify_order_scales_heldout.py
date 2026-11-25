"""Held-out validation of the order-scale trim, split by capture session.

Why this exists
---------------
`tools/verify_order_scales.py` reported "208/208 identical" for `[0.75, 0.9]`.
That number is real, but it cannot be used as *validation* evidence, because the
same 208 frames are what the scale set was chosen on: scanning every scale pair
and keeping the one that reproduced the baseline output is fitting, and fitting
on a set then measuring on it proves nothing. The honest description of that
result is "the candidate reproduces the baseline on the selection set".

This tool does the split the selection never saw: whole capture sessions are
held out, so a frame in the validation half shares a session with no frame in the
training half. Splitting by frame instead would leak, because consecutive frames
from one recording are near-duplicates of each other — the same customers, the
same dishes, often the same animation phase.

Protocol
--------
1. Group frames by their capture session (the parent directory, which is the
   session id `YYYYMMDD-HHMMSS` under `logs/capture/...`). Loose asset frames
   form one group per directory.
2. Deterministically assign whole groups to a split, so any two runs of this
   tool agree without a seed file (`--holdout-modulo`, default 3: session index
   mod 3 == 0 is held out).
3. Report both halves separately, and report the *structure* of the difference
   rather than only counts: the observation semantics (customer ids, dishes,
   quantities, boxes) must be identical, not just "the same number of hits".

`--per-template` mode
---------------------
The default comparison applies one scale set to every template. That is the
wrong shape for the shipped policy: dropping `0.9` from `order:chicken_row2`
drifts 32 of 220 real frames, while dropping it from each of the other six
drifts 0. A single global set therefore cannot express "keep `0.9` only where
it earns its `matchTemplate` pass".

With `--per-template`, the *dead* scales are derived from the selection split
only — a scale is kept for a template iff it produced a detection that survived
`_dedupe` + `_dedupe_same_food` somewhere in the selection half — and that
derived policy is then validated on the held-out half. Nothing about the held-out
split influences what is kept, so the reported agreement is a real held-out
result rather than a reproduction of the fitting set.

Exits non-zero if the held-out half shows any structural difference, so this can
gate a claim.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]

from core.config import load_config  # noqa: E402
from core.layout_profile import LayoutProfile  # noqa: E402
from core.vision_engine import TemplateLibrary, VisionEngine  # noqa: E402

DEFAULT_BASELINE = (0.75, 0.9, 1.0, 1.15, 1.3)
DEFAULT_CANDIDATE = (0.75, 0.9)


def _session_of(path: Path) -> str:
    """The capture session a frame belongs to.

    Frames under `logs/capture/<kind>/<session>/` belong to `<kind>/<session>`;
    anything else is grouped by its own directory. Grouping by directory (never
    by frame) is what keeps near-duplicate consecutive frames on one side.
    """
    rel = path.relative_to(ROOT)
    parts = rel.parts
    if len(parts) >= 4 and parts[0] == "logs" and parts[1] == "capture":
        return f"{parts[2]}/{parts[3]}"
    return str(rel.parent)


def collect_frames() -> dict[str, list[tuple[Path, object]]]:
    import cv2

    by_session: dict[str, list[tuple[Path, object]]] = defaultdict(list)
    for base in ("assets/fixtures/real", "assets/reference/real_session"):
        for path in sorted((ROOT / base).glob("*.png")):
            img = cv2.imread(str(path))
            if img is not None and img.shape[:2] == (720, 1612):
                by_session[_session_of(path)].append((path, img))
    logs = ROOT / "logs"
    if logs.exists():
        for path in sorted(logs.rglob("*.png")):
            img = cv2.imread(str(path))
            if img is not None and img.shape[:2] == (720, 1612):
                by_session[_session_of(path)].append((path, img))
    return dict(by_session)


def split_sessions(sessions: list[str], holdout_modulo: int) -> tuple[list[str], list[str]]:
    """Deterministic, session-level split. No frame ever crosses the boundary."""
    ordered = sorted(sessions)
    train = [s for i, s in enumerate(ordered) if i % holdout_modulo != 0]
    held = [s for i, s in enumerate(ordered) if i % holdout_modulo == 0]
    return train, held


def _box_tuple(box) -> tuple:
    return (int(box.x), int(box.y), int(box.w), int(box.h))


def detect_signature(hits) -> list[tuple]:
    """The observation semantics of one frame, not merely its hit count.

    Template name plus the exact box a downstream consumer would act on. Two
    detections that differ here are different observations even when the counts
    match, which is why the comparison is on this and not on `len(hits)`.
    """
    return sorted((str(h.label), _box_tuple(h.box), round(float(h.confidence), 3))
                  for h in hits)


def _pipeline_signature(engine, img, names, roi) -> list[tuple]:
    """What `OrderDetector.detect()` actually keeps, not the raw hit list.

    The comparison must be at the level of the consumer contract. A scale that
    only ever contributes a hit which `_dedupe` then throws away is *not*
    load-bearing, even though it changes the raw `detect_any` output: the extra
    hit is a duplicate of one already found at the scale that survives.

    This matters concretely. `order:burger` at scale 0.9 produces a second,
    lower-confidence box (conf ≈ 0.732 against 0.946 at 0.75) on the same card,
    which `_dedupe(center_frac=0.45)` removes. Comparing raw hits therefore
    reports drift on frames where the shipped pipeline is byte-identical.
    """
    from core.order_detector import _dedupe, _dedupe_same_food

    hits = engine.detect_any(img, names, region=roi)
    hits = _dedupe(hits, center_frac=0.45)
    hits = _dedupe_same_food(hits, max_dx=16, max_dy=24, max_dy_frac=0.60)
    return detect_signature(hits)


def compare(library, engine, frames, names, roi, baseline, candidate) -> dict:
    """Compare two scale sets on one group of frames, structurally.

    Scales are set on the template objects directly (the same mechanism
    `verify_order_scales.py` uses), so nothing about the engines is bypassed.
    """
    identical = different = with_icons = 0
    examples: list[str] = []
    for path, img in frames:
        for name in names:
            library.templates[name].scales = baseline
        want = _pipeline_signature(engine, img, names, roi)
        for name in names:
            library.templates[name].scales = candidate
        got = _pipeline_signature(engine, img, names, roi)
        if want:
            with_icons += 1
        if want == got:
            identical += 1
        else:
            different += 1
            if len(examples) < 5:
                only_want = [w for w in want if w not in got]
                only_got = [g for g in got if g not in want]
                examples.append(
                    f"{path.relative_to(ROOT)}: baseline-only={only_want} candidate-only={only_got}")
    return {"frames": len(frames), "with_icons": with_icons,
            "identical": identical, "different": different, "examples": examples}


def derive_live_scales(library, engine, frames, names, roi,
                       baseline=DEFAULT_BASELINE) -> dict[str, tuple[float, ...]]:
    """Per-template scales that actually earn their `matchTemplate` pass.

    A scale is kept for a template iff, somewhere in this frame group, it
    produced a detection that survived both dedupe stages. Both stages are
    imported rather than reimplemented: the question is what the *shipped*
    pipeline does with the hit, not what a local approximation thinks it should.

    A template with no surviving hit keeps its smallest scale so the caller still
    gets a template-shaped entry; that is a scope choice, not a detection claim.
    """
    from core.order_detector import _dedupe, _dedupe_same_food

    alive: dict[tuple[str, float], int] = defaultdict(int)
    for _path, img in frames:
        for name in names:
            library.templates[name].scales = baseline
        hits = engine.detect_any(img, names, region=roi)
        hits = _dedupe(hits, center_frac=0.45)
        hits = _dedupe_same_food(hits, max_dx=16, max_dy=24, max_dy_frac=0.60)
        for hit in hits:
            scale = hit.extra.get("scale")
            if scale is not None:
                alive[(hit.label, float(scale))] += 1
    derived: dict[str, tuple[float, ...]] = {}
    for name in names:
        keep = tuple(s for s in baseline if alive[(name, float(s))] > 0)
        derived[name] = keep or (min(baseline),)
    return derived


def compare_per_template(library, engine, frames, names, roi, baseline,
                         policy: dict[str, tuple[float, ...]]) -> dict:
    """Like `compare`, but the candidate is a per-template scale map."""
    identical = different = with_icons = 0
    examples: list[str] = []
    for path, img in frames:
        for name in names:
            library.templates[name].scales = baseline
        want = _pipeline_signature(engine, img, names, roi)
        for name in names:
            library.templates[name].scales = policy[name]
        got = _pipeline_signature(engine, img, names, roi)
        if want:
            with_icons += 1
        if want == got:
            identical += 1
        else:
            different += 1
            if len(examples) < 5:
                only_want = [w for w in want if w not in got]
                only_got = [g for g in got if g not in want]
                examples.append(
                    f"{path.relative_to(ROOT)}: baseline-only={only_want} candidate-only={only_got}")
    return {"frames": len(frames), "with_icons": with_icons,
            "identical": identical, "different": different, "examples": examples}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--holdout-modulo", type=int, default=3,
                        help="session index %% N == 0 is held out (default 3)")
    parser.add_argument("--candidate", default="0.75,0.9",
                        help="candidate scales, comma separated")
    parser.add_argument("--per-template", action="store_true",
                        help="derive per-template scales on the selection split, "
                             "then validate them on the held-out split")
    args = parser.parse_args()

    candidate = tuple(float(v) for v in args.candidate.split(",") if v.strip())
    by_session = collect_frames()
    if not by_session:
        print("no 1612x720 frames found", file=sys.stderr)
        return 1
    train, held = split_sessions(list(by_session), args.holdout_modulo)
    if not held:
        print(f"holdout_modulo={args.holdout_modulo} left nothing out "
              f"({len(by_session)} sessions)", file=sys.stderr)
        return 1

    cfg = load_config(str(ROOT / "config.yaml")).data
    vision = cfg["vision"]
    library = TemplateLibrary(ROOT / vision["template_dir"], vision)
    engine = VisionEngine(library, vision)
    profile = LayoutProfile.load(ROOT / vision["profile_path"])
    roi = profile.scaled_roi("orders", 1612, 720)
    names = sorted(n for n in library.names() if n.startswith("order:"))
    if not names:
        print("no order:* templates", file=sys.stderr)
        return 1

    print(f"sessions: {len(by_session)} total -> {len(train)} selection, {len(held)} held out")
    print(f"          (split by session, modulo {args.holdout_modulo}; frames never cross)")
    print(f"baseline scales: {list(DEFAULT_BASELINE)}")

    if args.per_template:
        train_frames = [f for s in train for f in by_session[s]]
        policy = derive_live_scales(library, engine, train_frames, names, roi)
        print("per-template scales derived from the SELECTION split only:")
        for name in names:
            print(f"  {name:24s} -> {list(policy[name])}")
        derived_calls = sum(len(policy[n]) for n in names)
        baseline_calls = len(names) * len(DEFAULT_BASELINE)
        print(f"matchTemplate calls per observation: baseline {baseline_calls} -> {derived_calls}")

        results = {}
        for label, sessions in (("SELECTION", train), ("HELD-OUT", held)):
            frames = [f for s in sessions for f in by_session[s]]
            res = compare_per_template(library, engine, frames, names, roi,
                                       DEFAULT_BASELINE, policy)
            results[label] = res
            print(f"\n{label}: {res['frames']} frames from {len(sessions)} sessions, "
                  f"{res['with_icons']} contain an order icon")
            print(f"          identical {res['identical']}  different {res['different']}")
            for line in res["examples"]:
                print(f"          DIFF {line}")
        held_res = results["HELD-OUT"]
    else:
        print(f"candidate scales: {list(candidate)}")
        results = {}
        for label, sessions in (("SELECTION", train), ("HELD-OUT", held)):
            frames = [f for s in sessions for f in by_session[s]]
            res = compare(library, engine, frames, names, roi, DEFAULT_BASELINE, candidate)
            results[label] = res
            print(f"\n{label}: {res['frames']} frames from {len(sessions)} sessions, "
                  f"{res['with_icons']} contain an order icon")
            print(f"          identical {res['identical']}  different {res['different']}")
            for line in res["examples"]:
                print(f"          DIFF {line}")
        held_res = results["HELD-OUT"]

    print("\nverdict")
    if held_res["different"] == 0:
        print(f"  the candidate reproduces the baseline on {held_res['frames']} HELD-OUT frames")
        print("  from sessions the scale selection never looked at.")
        if held_res["with_icons"] == 0:
            print("  CAVEAT: none of those frames contain an order icon, so this proves")
            print("          non-interference off the ordering path, not detection quality.")
        return 0
    print(f"  FAIL: {held_res['different']} held-out frames change under the candidate.")
    print("  The selection-set result does not generalise; revisit the scale trim.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())