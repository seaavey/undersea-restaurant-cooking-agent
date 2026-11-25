"""The startup gate: a journal nobody reads protects nothing.

`ActionJournal` can prove a gesture may have reached the game, but the executor is
the only thing that writes it. These tests pin the other half of the contract — the
preflight that runs before a live session navigates or spends a ticket, and the
CLI an operator uses to close an unresolved action with their own eyes.

The policy, restated as assertions:

* an unresolved IRREVERSIBLE action from an earlier run blocks a live start;
* the journal the current process is writing never blocks itself;
* reversible actions never block — repeating a serve costs nothing;
* a torn tail escalates an intent-only irreversible action, because the torn
  record could be its dispatch record;
* nothing is auto-retried, auto-closed, or guessed.
"""

from __future__ import annotations

import json

import pytest

from core.action_journal import ActionJournal
from core.journal_recovery import (
    find_action,
    reconcile_action,
    scan_journals,
)


def write_intent(path, action_id="mulai#1", action_type="TAP_MULAI", **extra):
    j = ActionJournal(path)
    j.note_intent(action_id, action_type, **extra)
    j.close()
    return path


def test_an_unreconciled_irreversible_action_blocks_a_live_start(tmp_path):
    write_intent(tmp_path / "action_journal-a.jsonl")
    verdict = scan_journals(tmp_path)

    assert verdict.ok is False
    assert [e["action_id"] for e in verdict.blocking] == ["mulai#1"]
    assert verdict.blocking[0]["outcome"] == "dispatch_unknown"
    assert "IRREVERSIBLE" in verdict.describe()
    assert "journal --list" in verdict.describe(), (
        "the refusal must tell the operator how to look, not just that it refused"
    )


def test_a_reversible_action_only_advises(tmp_path):
    write_intent(tmp_path / "action_journal-b.jsonl", "serve#1", "SERVE_CUSTOMER")
    verdict = scan_journals(tmp_path)

    assert verdict.ok is True, "a serve is safe to repeat, so it must not block"
    assert verdict.advisory and not verdict.blocking
    assert "safe to repeat" in verdict.describe()


def test_a_clean_journal_directory_passes_without_comment(tmp_path):
    verdict = scan_journals(tmp_path)
    assert verdict.ok is True
    assert verdict.describe() == "journal preflight: clean"


def test_the_current_run_never_blocks_itself(tmp_path):
    """The live process is actively writing intents; it must not gate on them."""
    write_intent(tmp_path / "action_journal-20261125-120000-999.jsonl")
    verdict = scan_journals(tmp_path, current_run_id="20261125-120000-999")
    assert verdict.ok is True
    assert verdict.journals_scanned == 0


def test_a_dispatch_uncertain_record_blocks(tmp_path):
    path = tmp_path / "action_journal-c.jsonl"
    j = ActionJournal(path)
    j.note_intent("mulai#2", "TAP_MULAI", point=(1, 2))
    j.note_dispatch_uncertain("mulai#2", "TAP_MULAI", error="adb timeout")
    j.close()
    verdict = scan_journals(tmp_path)
    assert verdict.ok is False
    assert verdict.blocking[0]["outcome"] == "dispatch_unknown"


def test_a_verified_action_does_not_block(tmp_path):
    path = tmp_path / "action_journal-d.jsonl"
    j = ActionJournal(path)
    j.note_intent("mulai#3", "TAP_MULAI", point=(1, 2))
    j.note_dispatched("mulai#3", "TAP_MULAI", ok=True)
    j.note_verified("mulai#3", "TAP_MULAI", verified=True, reason="round clock advanced")
    j.close()
    verdict = scan_journals(tmp_path)
    assert verdict.ok is True
    assert not verdict.blocking


def test_a_torn_tail_is_reported_and_never_parsed(tmp_path):
    path = tmp_path / "action_journal-e.jsonl"
    path.write_text(
        '{"ts":1,"action_id":"m1","action_type":"TAP_MULAI","stage":"intent"}\n'
        '{"ts":2,"action_id":"m1","action_type":"TAP_MULAI","stage":"dispat'  # torn
    )
    verdict = scan_journals(tmp_path)
    assert verdict.torn_tail is True
    assert verdict.corrupt_lines == 1
    assert verdict.ok is False, (
        "the torn record could be the dispatch record of this irreversible tap, "
        "so it must still block"
    )


def test_a_torn_tail_does_not_upgrade_a_verified_action(tmp_path):
    """A verified verdict is stronger evidence than a missing line."""
    path = tmp_path / "action_journal-f.jsonl"
    path.write_text(
        '{"ts":1,"action_id":"m1","action_type":"TAP_MULAI","stage":"intent"}\n'
        '{"ts":2,"action_id":"m1","action_type":"TAP_MULAI","stage":"dispatched",'
        '"dispatch_ok":true}\n'
        '{"ts":3,"action_id":"m1","action_type":"TAP_MULAI","stage":"verified",'
        '"verified":true,"reason":"round started"}\n'
        '{"ts":4,"action_id":"m1","action_type":"TAP_MULAI","stage":"tor'
    )
    verdict = scan_journals(tmp_path)
    assert verdict.ok is True
    assert verdict.torn_tail is True
    assert verdict.corrupt_lines == 1


def test_reconciling_without_observation_is_refused(tmp_path):
    path = write_intent(tmp_path / "action_journal-g.jsonl")
    result = reconcile_action(path, "mulai#1", observed=False, reason="")
    assert result["resolved"] is False
    assert "fresh game observation" in result["reason"]
    # And it still blocks afterwards.
    assert scan_journals(tmp_path).ok is False


def test_reconciling_with_observation_clears_the_gate(tmp_path):
    path = write_intent(tmp_path / "action_journal-h.jsonl")
    result = reconcile_action(path, "mulai#1", observed=True, reason="lobby, no round")
    assert result["resolved"] is True
    assert scan_journals(tmp_path).ok is True


def test_reconciling_an_absent_action_is_a_clean_no_op(tmp_path):
    path = write_intent(tmp_path / "action_journal-i.jsonl")
    result = reconcile_action(path, "does-not-exist", observed=True, reason="x")
    assert result["resolved"] is False
    assert "no unresolved action" in result["reason"]


def test_recovery_is_idempotent(tmp_path):
    write_intent(tmp_path / "action_journal-j.jsonl")
    first = scan_journals(tmp_path)
    second = scan_journals(tmp_path)
    assert first.summary() == second.summary(), (
        "reading the journal must not change what it says"
    )


def test_find_action_locates_the_journal_holding_it(tmp_path):
    a = write_intent(tmp_path / "action_journal-1.jsonl", "mulai#1")
    write_intent(tmp_path / "action_journal-2.jsonl", "serve#9", "SERVE_CUSTOMER")
    found = find_action(tmp_path, "mulai#1")
    assert found == a
    assert find_action(tmp_path, "nope") is None


def test_multiple_journals_are_all_scanned(tmp_path):
    write_intent(tmp_path / "action_journal-1.jsonl", "mulai#1")
    write_intent(tmp_path / "action_journal-2.jsonl", "mulai#2")
    verdict = scan_journals(tmp_path)
    assert verdict.journals_scanned == 2
    assert {e["action_id"] for e in verdict.blocking} == {"mulai#1", "mulai#2"}


def test_summary_is_json_serialisable(tmp_path):
    write_intent(tmp_path / "action_journal-k.jsonl")
    verdict = scan_journals(tmp_path)
    json.dumps(verdict.summary())          # must not raise


# ------------------------------------------- reconciliation must cite evidence
def test_an_irreversible_action_needs_a_reason_not_just_a_tick(tmp_path):
    """A bare boolean is an unchecked assertion for a ticketed gesture."""
    path = write_intent(tmp_path / "action_journal-l.jsonl")
    result = reconcile_action(path, "mulai#1", observed=True, reason="")
    assert result["resolved"] is False
    assert "--reason" in result["reason"]
    assert scan_journals(tmp_path).ok is False, "it must still block afterwards"


def test_whitespace_is_not_a_reason(tmp_path):
    path = write_intent(tmp_path / "action_journal-m.jsonl")
    result = reconcile_action(path, "mulai#1", observed=True, reason="   \n\t ")
    assert result["resolved"] is False


def test_a_reason_naming_the_evidence_closes_it(tmp_path):
    path = write_intent(tmp_path / "action_journal-n.jsonl")
    result = reconcile_action(path, "mulai#1", observed=True,
                              reason="lobby visible, no round clock, tickets unchanged")
    assert result["resolved"] is True
    assert scan_journals(tmp_path).ok is True


def test_a_reversible_action_may_be_closed_without_a_reason(tmp_path):
    """Repeating a serve costs one gesture, so the bar stays lower."""
    path = write_intent(tmp_path / "action_journal-o.jsonl", "serve#1", "SERVE_CUSTOMER")
    result = reconcile_action(path, "serve#1", observed=True, reason="")
    assert result["resolved"] is True
