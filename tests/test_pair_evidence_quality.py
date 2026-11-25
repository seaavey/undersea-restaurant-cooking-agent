"""The pairing tool must refuse to present a whole-round pair as serve evidence.

The 52 work items in `logs/labels/workitems.jsonl` look like a dataset: 52 rows, each
with a before frame, an after frame and an action timestamp. They are not. Every row
points at the *same* pair — the TAP_MULAI snapshot and the CONFIRM_ROUND_END snapshot
— so all 52 share one before frame and one after frame, and the gap is the whole round
(126.0 s).

A card that disappeared at some point in those 126 seconds cannot be attributed to one
press, so no honest label exists for those rows. Emitting them without a warning is
worse than emitting nothing, because a reviewer sees a populated file and assumes it
is workable.

These tests pin the warning so the situation cannot silently reappear.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "pair_serve_evidence.py"


def test_action_window_is_documented_and_tight():
    """The threshold must stay a measured number, not an arbitrary one."""
    src = TOOL.read_text(encoding="utf-8")
    assert "ACTION_WINDOW_SECONDS" in src
    ns: dict = {}
    for line in src.splitlines():
        if line.startswith("ACTION_WINDOW_SECONDS"):
            exec(line, ns)  # noqa: S102 - reading a literal from our own source
            break
    assert ns["ACTION_WINDOW_SECONDS"] == pytest.approx(2.0)


def test_a_whole_round_pair_is_labelled_not_action_level(tmp_path):
    """Run the real tool and require the explicit refusal text."""
    round_events = ROOT / "logs" / "rounds" / "play_round_events-20261124-151735-200387.jsonl"
    shots = ROOT / "logs" / "capture" / "navigator" / "20261124-151735"
    if not round_events.exists() or not shots.exists():
        pytest.skip("the 151735 round or its snapshots are absent from this checkout")

    out = tmp_path / "items.jsonl"
    proc = subprocess.run(
        [sys.executable, str(TOOL), "--screenshots", str(shots),
         "--events", str(round_events), "--out", str(out)],
        capture_output=True, text=True, cwd=ROOT, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    text = proc.stdout

    assert "NOT ACTION-LEVEL EVIDENCE" in text, (
        "the tool must say the pairs do not bracket an action; it emitted "
        f"{len(out.read_text().splitlines()) if out.exists() else 0} rows"
    )
    assert "0/52 items bracket their action" in text or "0/" in text
    assert "ABSENT GROUND TRUTH" in text

    # And the claim is true: one before frame, one after frame for every row.
    rows = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    assert rows, "the tool should still write the file so the gap is inspectable"
    assert len({r["before_frame"] for r in rows}) == 1
    assert len({r["after_frame"] for r in rows}) == 1
    assert {r["label"] for r in rows} == {"unscored"}, (
        "the tool must never invent a label, even for unusable evidence"
    )
    assert all(r["gap_seconds"] > 2.0 for r in rows)


def test_the_warning_names_a_real_fix():
    """A diagnosis without a next step gets ignored; the fix must exist."""
    src = TOOL.read_text(encoding="utf-8")
    assert "tools/record_session.py" in src
    assert (ROOT / "tools" / "record_session.py").exists(), (
        "the tool points the reader at record_session.py; that file must exist"
    )
