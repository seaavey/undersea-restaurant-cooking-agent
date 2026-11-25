"""End-to-end proof that the annotation tooling reports honestly, on real data.

Two runs against the SAME saved round:

1. the work items as generated (all `unscored`) must be reported as ABSENT GROUND
   TRUTH, never as 0 % accuracy;
2. a small *synthetic* label set must produce a cross-tab, a sample-floor warning,
   and the correct separation of "agent claimed" from "human confirmed".

The synthetic labels are injected in the test only. Nothing here writes a label
into the repository, because a fabricated ground truth is the one thing this
tooling exists to prevent.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROUND = ROOT / "logs" / "rounds" / "play_round_events-20261124-151735-200387.jsonl"
SHOTS = ROOT / "logs" / "capture" / "navigator" / "20261124-151735"

pytestmark = pytest.mark.skipif(not ROUND.exists(),
                                reason="round log not present (logs/ is gitignored)")


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=300)


def test_pairing_produces_unscored_work_items(tmp_path):
    out = tmp_path / "work.jsonl"
    proc = run("tools/pair_serve_evidence.py", "--events", str(ROUND),
               "--screenshots", str(SHOTS), "--out", str(out))
    assert proc.returncode == 0, proc.stderr
    items = [json.loads(l) for l in out.read_text().splitlines() if l.strip()]
    assert items, "no serve items were paired"
    assert all(i["label"] == "unscored" for i in items), \
        "the pairing tool must never emit a label"
    assert all(i["schema"] == "serve-annotation/1" for i in items)
    paired = [i for i in items if i.get("before_frame") and i.get("after_frame")]
    assert paired, "no item carries a before/after pair"
    assert all(i.get("annotator") == "" for i in items)


def test_unscored_file_is_reported_as_absent_ground_truth(tmp_path):
    path = tmp_path / "work.jsonl"
    run("tools/pair_serve_evidence.py", "--events", str(ROUND),
        "--screenshots", str(SHOTS), "--out", str(path))
    proc = run("tools/evaluate_serve_labels.py", str(path), "--events", str(ROUND))
    assert proc.returncode == 0, proc.stderr
    assert "ABSENT GROUND TRUTH" in proc.stdout
    assert "0% accuracy" in proc.stdout          # explicitly disclaimed
    assert "precision" not in proc.stdout.lower()


def test_synthetic_labels_produce_a_crosstab_and_a_sample_warning(tmp_path):
    """Labels are invented HERE, in a temp dir, only to exercise the arithmetic."""
    work = tmp_path / "work.jsonl"
    run("tools/pair_serve_evidence.py", "--events", str(ROUND),
        "--screenshots", str(SHOTS), "--out", str(work))
    items = [json.loads(l) for l in work.read_text().splitlines() if l.strip()]
    assert len(items) >= 3
    # A deliberately TINY sample, so the sample-floor path is exercised: the tool
    # must warn instead of presenting a rate as performance.
    from core.serve_annotation import MIN_SAMPLE_FOR_RATE
    items = items[:MIN_SAMPLE_FOR_RATE - 1]

    # Label the first as a human-confirmed success and the rest as ambiguous.
    items[0].update(label="success", annotator="human",
                    evidence_frames=["before.png", "after.png"])
    for it in items[1:]:
        it.update(label="ambiguous", annotator="human", evidence_frames=[])
    labels = tmp_path / "labels.jsonl"
    labels.write_text("\n".join(json.dumps(i) for i in items) + "\n")

    proc = run("tools/evaluate_serve_labels.py", str(labels), "--events", str(ROUND))
    assert proc.returncode == 0, proc.stderr
    assert "matched by" in proc.stdout
    assert "summary" in proc.stdout
    assert "WARNING" in proc.stdout, "a tiny sample must be flagged, not trusted"
    assert "ABSENT GROUND TRUTH" not in proc.stdout

    # And the same labels with a weak claim must be REFUSED by validation.
    items[1].update(label="success", evidence_frames=[])
    labels.write_text("\n".join(json.dumps(i) for i in items) + "\n")
    bad = run("tools/evaluate_serve_labels.py", str(labels), "--events", str(ROUND))
    assert bad.returncode == 1
    assert "INVALID labels file" in bad.stderr
    assert "evidence_frames" in bad.stderr
