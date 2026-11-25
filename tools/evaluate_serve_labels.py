"""Report serve-verification accuracy from human labels.

Reads a labels file produced by `tools/pair_serve_evidence.py` (or written by hand)
and the round events it refers to, then prints the agent's claims next to the human
labels. It never upgrades a label, and it refuses to present a rate as performance
when the sample is too small.

Usage::

    .venv/bin/python tools/evaluate_serve_labels.py logs/labels/labels.jsonl \\
        --events logs/rounds/play_round_events-20261124-151735-200387.jsonl

    # several rounds at once
    .venv/bin/python tools/evaluate_serve_labels.py labels.jsonl \\
        --events logs/rounds/play_round_events-*.jsonl --json-out report.json

Exit codes: 0 report produced, 1 invalid labels file, 2 unreadable input.

An all-`unscored` file is a legitimate state (the tooling exists, nobody has
labelled yet) and is reported as such, not as 0 % accuracy.
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.serve_annotation import (LABELS, MIN_SAMPLE_FOR_RATE,  # noqa: E402
                                   AnnotationError, accuracy_report, compare, load)

ROOT = Path(__file__).resolve().parents[1]


def load_events(patterns: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for pattern in patterns:
        p = Path(pattern)
        if not p.is_absolute():
            p = ROOT / pattern
        matches = sorted(glob.glob(str(p))) or ([str(p)] if p.exists() else [])
        for m in matches:
            path = Path(m)
            round_name = path.stem
            for raw in path.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                # The events file does not carry its own round name; attach it so
                # comparisons can be keyed per round instead of per customer.
                rec.setdefault("round", round_name)
                out.append(rec)
    return out


def print_crosstab(crosstab: dict[str, Any]) -> None:
    table = crosstab.get("table") or {}
    buckets = sorted({b for row in table.values() for b in row})
    labels = [lab for lab in LABELS if lab in table]
    if not labels:
        print("  (no comparisons: nothing has a human label that overlaps a serve_verify)")
        return
    width = max(12, *(len(lab) for lab in labels)) + 2
    header = "human label".ljust(width) + "".join(b.rjust(18) for b in buckets)
    print(header)
    print("-" * len(header))
    for lab in labels:
        row = table[lab]
        print(lab.ljust(width) + "".join(str(row.get(b, 0)).rjust(18) for b in buckets))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("labels")
    ap.add_argument("--events", nargs="+", required=True)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    labels_path = Path(args.labels)
    if not labels_path.is_absolute():
        labels_path = ROOT / args.labels
    try:
        annotations = load(labels_path)
    except AnnotationError as exc:
        print(f"INVALID labels file: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"cannot read labels: {exc}", file=sys.stderr)
        return 2

    events = load_events(args.events)
    if not events:
        print("no events loaded", file=sys.stderr)
        return 2

    counts: dict[str, int] = {lab: 0 for lab in LABELS}
    for ann in annotations:
        counts[ann.label] += 1
    scored = len(annotations) - counts["unscored"]

    print(f"labels file : {labels_path}")
    print(f"annotations : {len(annotations)}")
    for lab in LABELS:
        if counts[lab]:
            print(f"  {lab:<12}{counts[lab]}")
    print()

    if scored == 0:
        print("No labelled rows yet — every annotation is 'unscored'.")
        print("This is reported as ABSENT GROUND TRUTH, not as 0% accuracy.")
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(
                {"annotations": len(annotations), "scored": 0,
                 "status": "no_ground_truth"}, indent=2), encoding="utf-8")
        return 0

    usable = [a for a in annotations if a.label != "unscored"]
    crosstab = compare(usable, events)
    report = accuracy_report(crosstab)

    print(f"matched by  : {crosstab['matched_by']}")
    print(f"comparisons : {crosstab['comparisons']} (labelled {len(usable)})\n")
    print_crosstab(crosstab)

    print("\nsummary")
    def show(key: str, pct: bool = False) -> None:
        value = report.get(key)
        if value is None:
            print(f"  {key:<26}not computable")
        elif pct:
            print(f"  {key:<26}{value*100:.1f}%")
        else:
            print(f"  {key:<26}{value}")

    show("agent_claimed_success")
    show("human_confirmed_of_those")
    show("human_confirmed_total")
    show("precision", pct=True)
    show("recall", pct=True)
    show("ambiguity_rate", pct=True)
    show("unknown_but_success")
    show("unknown_but_expired")
    show("unknown_but_not_served")

    if not report.get("sample_sufficient"):
        print(f"\n  WARNING: below the {MIN_SAMPLE_FOR_RATE}-sample floor — these rates are")
        print("  reported for completeness and must not be quoted as performance.")

    unmatched = crosstab.get("unmatched") or []
    if unmatched:
        print(f"\n  {len(unmatched)} annotation(s) had no matching serve_verify event:")
        for u in unmatched[:5]:
            print(f"    {u['round']}/{u['customer']} ({u['label']}): {u['why']}")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(
            {"annotations": len(annotations), "scored": scored,
             "crosstab": crosstab, "report": report}, indent=2), encoding="utf-8")
        print(f"\nreport -> {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
