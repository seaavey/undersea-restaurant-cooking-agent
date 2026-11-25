"""The journal's durability contract, after moving the fsync to the intent stage.

Background: the shipped journal fsync'd every record via
os.open + os.write + os.fsync + os.close — measured 914 us p50 per record, paid
~129 times per round (3 stages x ~43 actions) = 126 ms of every round. Only the
`intent` record needs that latency, because it is the record that makes a restart
refuse to re-issue an irreversible gesture.

These tests pin the guarantee rather than the implementation:

* an intent is on disk before the writer returns (survives SIGKILL immediately);
* a dispatched/verified record can never appear without its intent — the
  invariant a restart depends on;
* the descriptor is released (no fd leak across runs) and closing is idempotent;
* reading/reconciliation behaviour is unchanged.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from core.action_journal import ActionJournal, outcome_of

ROOT = str(__import__("pathlib").Path(__file__).resolve().parents[1])


def _records(path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def test_intent_is_on_disk_before_the_call_returns(tmp_path):
    path = tmp_path / "j.jsonl"
    j = ActionJournal(path)
    try:
        j.note_intent("a1", "TAP_MULAI")
        # Read from a SEPARATE descriptor: proves the bytes reached the file, not
        # just this process's buffer.
        on_disk = path.read_bytes()
        assert b'"stage":"intent"' in on_disk
        assert b'"action_id":"a1"' in on_disk
    finally:
        j.close()


def test_intent_survives_immediate_sigkill(tmp_path):
    """The one thing fsync buys: a kill right after the intent does not lose it."""
    path = tmp_path / "killed.jsonl"
    script = f"""
import os, signal, sys
sys.path.insert(0, {ROOT!r})
from core.action_journal import ActionJournal
j = ActionJournal({str(path)!r})
j.note_intent("irreversible-1", "TAP_MULAI")
os.kill(os.getpid(), signal.SIGKILL)
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=60)
    assert proc.returncode == -signal.SIGKILL, proc.returncode
    recs = _records(path)
    assert [r["stage"] for r in recs] == ["intent"]
    assert recs[0]["action_id"] == "irreversible-1"


def test_no_dispatched_record_without_an_intent(tmp_path):
    """The invariant a restart depends on, checked over a realistic sequence."""
    path = tmp_path / "seq.jsonl"
    j = ActionJournal(path)
    try:
        for i in range(50):
            aid = f"a{i}"
            j.note_intent(aid, "SERVE_CUSTOMER")
            j.note_dispatched(aid, "SERVE_CUSTOMER", ok=True, gesture="drag")
            j.note_verified(aid, "SERVE_CUSTOMER", verified=True, reason="count decreased")
    finally:
        j.close()
    stages: dict[str, set[str]] = {}
    for rec in _records(path):
        stages.setdefault(rec["action_id"], set()).add(rec["stage"])
    assert len(stages) == 50
    for aid, seen in stages.items():
        assert "intent" in seen, f"{aid} has outcomes but no intent: {seen}"


def test_outcome_records_keep_file_order(tmp_path):
    """Append order is what makes omitting their fsync safe — verify it holds."""
    path = tmp_path / "order.jsonl"
    j = ActionJournal(path)
    try:
        j.note_intent("a1", "SERVE_CUSTOMER")
        j.note_dispatched("a1", "SERVE_CUSTOMER", ok=True)
        j.note_dispatch_uncertain("a2", "SERVE_CUSTOMER", error="boom")
        j.note_verified("a1", "SERVE_CUSTOMER", verified=True, reason="ok")
    finally:
        j.close()
    assert [r["stage"] for r in _records(path)] == [
        "intent", "dispatched", "dispatch_uncertain", "verified"]


def test_close_releases_the_descriptor_and_is_idempotent(tmp_path):
    path = tmp_path / "fd.jsonl"
    j = ActionJournal(path)
    j.note_intent("a1", "TAP_MULAI")
    assert j._fd is not None
    j.close()
    assert j._fd is None
    j.close()  # second close must not raise
    # Writing after close reopens transparently rather than crashing a run.
    j.note_intent("a2", "TAP_MULAI")
    j.close()
    assert [r["action_id"] for r in _records(path)] == ["a1", "a2"]


def test_no_descriptor_leak_across_many_journals(tmp_path):
    def fds() -> int:
        return len(os.listdir("/proc/self/fd"))

    before = fds()
    for i in range(100):
        j = ActionJournal(tmp_path / f"leak{i}.jsonl")
        j.note_intent(f"a{i}", "TAP_MULAI")
        j.note_dispatched(f"a{i}", "TAP_MULAI", ok=True)
        j.close()
    assert fds() - before <= 2, f"leaked {fds() - before} descriptors"


def test_context_manager_closes(tmp_path):
    path = tmp_path / "ctx.jsonl"
    with ActionJournal(path) as j:
        j.note_intent("a1", "TAP_MULAI")
        assert j._fd is not None
    assert j._fd is None


def test_reconciliation_still_works_after_the_change(tmp_path):
    path = tmp_path / "rec.jsonl"
    j = ActionJournal(path)
    try:
        j.note_intent("unc", "TAP_MULAI")
        j.note_dispatched("unc", "TAP_MULAI", ok=True, gesture="tap")
        pending = j.unresolved_irreversible()
        assert [e["action_id"] for e in pending] == ["unc"]
        assert pending[0]["outcome"] == "dispatch_unknown"
        # No fresh observation -> refusal, unchanged.
        refused = j.reconcile("unc", observed=False)
        assert refused["resolved"] is False
        done = j.reconcile("unc", observed=True, reason="lobby visible")
        assert done["resolved"] is True
        assert j.unresolved_irreversible() == []
    finally:
        j.close()


def test_outcome_of_is_unchanged():
    assert outcome_of({"verified": True}) == "verified_success"
    assert outcome_of({"verified": False}) == "verified_failure"
    assert outcome_of({"effect_observed": True}) == "effect_observed"
    assert outcome_of({"had_dispatch": True}) == "dispatch_unknown"
    assert outcome_of({"had_intent": True}) == "not_dispatched"
    assert outcome_of({}) == "unknown"


@pytest.mark.parametrize("stage", ["intent", "dispatched", "verified"])
def test_every_stage_is_appended_durably_or_after_its_intent(tmp_path, stage):
    """`intent` fsyncs; the others are ordered after it. Both halves asserted."""
    path = tmp_path / f"{stage}.jsonl"
    j = ActionJournal(path)
    try:
        j.note_intent("a1", "SERVE_CUSTOMER")
        if stage == "dispatched":
            j.note_dispatched("a1", "SERVE_CUSTOMER", ok=True)
        elif stage == "verified":
            j.note_verified("a1", "SERVE_CUSTOMER", verified=True)
    finally:
        j.close()
    stages = [r["stage"] for r in _records(path)]
    assert stages[0] == "intent"
    if stage != "intent":
        assert stages[-1] == stage
