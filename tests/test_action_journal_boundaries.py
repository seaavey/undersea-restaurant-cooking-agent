"""Crash/restart boundaries for the action journal (Phase 3 of the v2 round).

Seven process-death points are enumerated, because they do NOT have the same
meaning and must not be collapsed into one boolean:

    1. before intent              -> nothing was sent; safe to retry
    2. after intent persisted     -> nothing was sent *yet*; safe to retry
    3. before gesture dispatch    -> identical to (2) from the game's view
    4. during gesture dispatch    -> UNKNOWN: the input may or may not have landed
    5. immediately after dispatch -> sent, but no effect observed yet
    6. before gameplay verification -> sent, no verdict
    7. after verification         -> terminal: success or failure, never retried

A successful ADB command proves the shell call returned. It never proves the
game accepted the action, so ``dispatch_ok=True`` is deliberately weaker than
``verified=True`` and the two are asserted separately below.

These are synthetic process-interruption simulations: no device, no gestures.
"""

from __future__ import annotations

import json
import os

import pytest

from core.action_journal import IRREVERSIBLE, ActionJournal, outcome_of


@pytest.fixture()
def journal(tmp_path) -> ActionJournal:
    return ActionJournal(tmp_path / "journal.jsonl")


def _stages(journal: ActionJournal) -> list[str]:
    return [r["stage"] for r in journal.records()]


# --------------------------------------------------------- 1. before any intent
def test_boundary_1_before_intent_leaves_no_trace_and_no_block(journal):
    assert journal.records() == []
    assert journal.unresolved() == []
    assert journal.unresolved_irreversible() == []
    assert journal.summary()["irreversible_needing_reconciliation"] == []


# -------------------------------------------------- 2. after intent is persisted
def test_boundary_2_irreversible_intent_reads_as_unknown(journal):
    """Boundary 2 for a ticketed tap: the journal cannot prove nothing was sent.

    The intent precedes the gesture, so "died before the tap" and "the tap went
    out but its dispatch record was lost" are indistinguishable on disk. An
    irreversible action must therefore be treated as possibly-sent.
    """
    journal.note_intent("a1", "TAP_MULAI", point=[1395, 647])

    [entry] = journal.unresolved()
    assert entry["outcome"] == "dispatch_unknown"
    assert entry["dispatch_unknown"] is True


def test_boundary_2_reversible_intent_reads_as_not_dispatched(journal):
    """A serve costs nothing to repeat, so the same ambiguity is harmless there."""
    journal.note_intent("b1", "SERVE_CUSTOMER", point=[800, 400])

    [entry] = journal.unresolved()
    assert entry["outcome"] == "not_dispatched"
    assert entry["dispatch_unknown"] is False


def test_boundary_2_an_undispatched_irreversible_action_is_still_flagged(journal):
    """Even 'not dispatched' must be looked at: the *goal* may be obsolete."""
    journal.note_intent("a1", "TAP_MULAI")
    assert [e["action_id"] for e in journal.unresolved_irreversible()] == ["a1"]


# ------------------------------------------------------ 3. before gesture dispatch
def test_boundary_3_intent_without_dispatch_is_distinct_from_unknown(journal):
    """Boundary 2 and 3 are the same game-visible state, and both are retryable."""
    journal.note_intent("a1", "SERVE_CUSTOMER")
    journal.note_intent("a2", "SERVE_CUSTOMER")

    outcomes = {e["action_id"]: e["outcome"] for e in journal.unresolved()}
    assert outcomes == {"a1": "not_dispatched", "a2": "not_dispatched"}


# --------------------------------------------------- 4. during gesture dispatch
def test_boundary_4_a_raise_during_dispatch_is_unknown_never_retried(journal):
    journal.note_intent("a1", "TAP_MULAI")
    journal.note_dispatch_uncertain("a1", "TAP_MULAI", error="adb timed out")

    [entry] = journal.unresolved()
    assert entry["outcome"] == "dispatch_unknown", (
        "a raised dispatch may still have reached the device; calling it "
        "'not dispatched' would invite a duplicate irreversible tap"
    )
    assert entry["dispatch_unknown"] is True
    assert [e["action_id"] for e in journal.unresolved_irreversible()] == ["a1"]


def test_boundary_4_uncertain_dispatch_cannot_be_closed_without_observation(journal):
    journal.note_intent("a1", "TAP_MULAI")
    journal.note_dispatch_uncertain("a1", "TAP_MULAI", error="timeout")

    refused = journal.reconcile("a1", observed=False, reason="assume it worked")
    assert refused["resolved"] is False
    assert "fresh game observation" in refused["reason"]
    assert journal.unresolved()[0]["outcome"] == "dispatch_unknown"


# -------------------------------------------------- 5. immediately after dispatch
def test_boundary_5_a_returned_command_is_not_a_success(journal):
    journal.note_intent("a1", "SERVE_CUSTOMER")
    journal.note_dispatched("a1", "SERVE_CUSTOMER", ok=True)

    [entry] = journal.unresolved()
    assert entry["dispatch_ok"] is True
    assert entry["verified"] is None
    assert entry["outcome"] == "dispatch_unknown", (
        "a successful ADB command must never be recorded as a verified game "
        "effect; only a fresh observation can do that"
    )


# ------------------------------------------------- 6. before gameplay verification
def test_boundary_6_dispatched_and_changed_reads_as_effect_observed(journal):
    """The screen moved, but nothing confirmed the *intended* effect."""
    journal.note_intent("a1", "SERVE_CUSTOMER")
    journal.note_dispatched("a1", "SERVE_CUSTOMER", ok=True, changed=True)

    [entry] = journal.unresolved()
    assert entry["outcome"] == "effect_observed"
    assert entry["verified"] is None


# ----------------------------------------------------------- 7. after verification
@pytest.mark.parametrize("verified,expected", [
    (True, "verified_success"),
    (False, "verified_failure"),
])
def test_boundary_7_a_verdict_is_terminal_and_leaves_the_unresolved_set(
        journal, verified, expected):
    journal.note_intent("a1", "SERVE_CUSTOMER")
    journal.note_dispatched("a1", "SERVE_CUSTOMER", ok=True)
    journal.note_verified("a1", "SERVE_CUSTOMER", verified=verified, reason="checked")

    assert journal.unresolved() == [], (
        "a verified action must leave the unresolved set; it is terminal even "
        "when it failed"
    )
    entry = {"verified": verified}
    assert outcome_of(entry) == expected


# ------------------------------------------------------------- irreversible rules
def test_the_irreversible_set_is_the_ticketed_gestures():
    assert IRREVERSIBLE == {"TAP_MULAI", "CONFIRM_ROUND_END"}
    assert "SERVE_CUSTOMER" not in IRREVERSIBLE


def test_reconciliation_with_a_fresh_observation_closes_an_irreversible_action(journal):
    journal.note_intent("a1", "TAP_MULAI")
    journal.note_dispatch_uncertain("a1", "TAP_MULAI", error="timeout")

    result = journal.reconcile("a1", observed=True, reason="gameplay clock visible")
    assert result["resolved"] is True and result["verified"] is True
    assert journal.unresolved() == []
    assert journal.summary()["irreversible_needing_reconciliation"] == []


def test_reconciliation_of_an_unknown_id_is_refused(journal):
    result = journal.reconcile("nope", observed=True)
    assert result["resolved"] is False
    assert "no unresolved action" in result["reason"]


# ------------------------------------------------------------- corruption / I/O
def test_a_torn_final_line_does_not_lose_the_earlier_records(journal):
    journal.note_intent("a1", "TAP_MULAI")
    journal.note_dispatched("a1", "TAP_MULAI", ok=True)
    with journal.path.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 1.0, "action_id": "a2", "stage": "int')

    records = journal.records()
    assert journal.corrupt_lines == 1
    assert len(records) == 2
    assert journal.unresolved()[0]["action_id"] == "a1"


def test_a_completely_garbage_journal_raises_nothing_and_reports_nothing(journal):
    journal.path.write_text("this is not json\nnor is this\n", encoding="utf-8")
    assert journal.records() == []
    assert journal.corrupt_lines == 2
    assert journal.unresolved() == []


def test_an_unknown_stage_is_surfaced_for_an_irreversible_action(journal):
    """Fail closed: an unrecognised stage on a ticketed gesture is not ignored.

    Ignoring it would mean a journal line we cannot interpret leaves no trace at
    all. For a reversible action that is harmless (it will simply be redone); for
    an irreversible one the safe reading is "unknown, go look at the game".
    """
    journal.path.write_text(
        json.dumps({"action_id": "a1", "action_type": "TAP_MULAI",
                    "stage": "something_new"}) + "\n",
        encoding="utf-8")
    [entry] = journal.unresolved()
    assert entry["outcome"] == "unknown"
    assert journal.unresolved_irreversible()[0]["action_id"] == "a1"


# ------------------------------------------------------- persistence across restart
def test_a_fresh_journal_object_sees_the_previous_processes_state(tmp_path):
    path = tmp_path / "journal.jsonl"
    first = ActionJournal(path)
    first.note_intent("a1", "TAP_MULAI", point=[1395, 647])
    first.note_dispatched("a1", "TAP_MULAI", ok=True)
    # ── process dies here, before verification ──

    second = ActionJournal(path)
    [entry] = second.unresolved()
    assert entry["action_id"] == "a1"
    assert entry["action_type"] == "TAP_MULAI"
    assert entry["outcome"] == "dispatch_unknown"
    assert second.summary()["irreversible_needing_reconciliation"] == ["a1"]


def test_the_intent_is_flushed_to_disk_before_the_call_returns(tmp_path):
    """fsync, not just a buffered write: a SIGKILL must still find the intent."""
    path = tmp_path / "journal.jsonl"
    journal = ActionJournal(path)
    journal.note_intent("a1", "TAP_MULAI", point=[1, 2])

    # Read the raw bytes with a separate descriptor, as a restarted process would.
    fd = os.open(path, os.O_RDONLY)
    try:
        raw = os.read(fd, 65536).decode("utf-8")
    finally:
        os.close(fd)
    assert raw.endswith("\n")
    assert json.loads(raw.strip())["stage"] == "intent"


def test_summary_counts_each_outcome_class_separately(journal):
    journal.note_intent("a1", "SERVE_CUSTOMER")                    # not_dispatched
    journal.note_intent("a2", "SERVE_CUSTOMER")
    journal.note_dispatched("a2", "SERVE_CUSTOMER", ok=True)       # dispatch_unknown
    journal.note_intent("a3", "TAP_MULAI")
    journal.note_dispatch_uncertain("a3", "TAP_MULAI")             # dispatch_unknown
    journal.note_intent("a4", "SERVE_CUSTOMER")
    journal.note_dispatched("a4", "SERVE_CUSTOMER", ok=True, changed=True)  # effect_observed

    counts = journal.summary()["unresolved_by_outcome"]
    assert counts == {"not_dispatched": 1, "dispatch_unknown": 2, "effect_observed": 1}
    assert journal.summary()["irreversible_needing_reconciliation"] == ["a3"]
