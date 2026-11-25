"""Crash/restart regression tests for the action journal.

The scenario these encode actually happened: on 2026-11-23 attempt 1 the process
tapped ``Mulai`` (irreversible, spends a ticket) and then died ~1 s later inside
the post-tap verification path. Nothing durable recorded that the gesture had
been *sent*, so the run could not distinguish "the ticket was spent" from "the
tap never landed".

The requirement: an intent is on disk before the gesture, and a missing outcome
must read as *unknown* — never as "did not happen" (which repeats an
irreversible action) and never as success (which hides it).
"""

from __future__ import annotations

import json

from core.action_journal import ActionJournal


def test_an_intent_is_durable_before_the_gesture_is_reported_as_sent(tmp_path):
    journal = ActionJournal(tmp_path / "journal.jsonl")
    journal.note_intent("a1", "TAP_MULAI", point=[1395, 647])

    # Simulate the process dying right here: only the intent exists on disk.
    on_disk = [json.loads(line) for line in
               (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert [r["stage"] for r in on_disk] == ["intent"]
    assert on_disk[0]["action_type"] == "TAP_MULAI"


def test_an_irreversible_intent_without_dispatch_reads_as_unknown(tmp_path):
    """Boundary 2/3: an irreversible tap may or may not have gone out.

    This test used to assert `not_dispatched` on the reasoning that "an intent
    with no dispatch record means nothing was sent". That reasoning does not hold
    for TAP_MULAI: the intent is written *before* the gesture, so the journal
    looks identical whether the process died just before the tap or just after it
    and before the dispatched record landed. The tap leaves no local trace in
    between. Since those two worlds differ by a ticket, the safe answer is
    `dispatch_unknown` — reconcile against a fresh observation, never auto-retry.
    """
    journal = ActionJournal(tmp_path / "journal.jsonl")
    journal.note_intent("a1", "TAP_MULAI")

    unresolved = journal.unresolved()
    assert len(unresolved) == 1
    assert unresolved[0]["outcome"] == "dispatch_unknown"
    assert unresolved[0]["dispatch_unknown"] is True
    assert unresolved[0]["verified"] is None


def test_a_crash_after_dispatch_before_verify_is_dispatch_unknown(tmp_path):
    """Boundary 5/6: the command returned, but the game's reaction is unknown."""
    journal = ActionJournal(tmp_path / "journal.jsonl")
    journal.note_intent("a1", "SERVE_CUSTOMER")
    journal.note_dispatched("a1", "SERVE_CUSTOMER", ok=True)

    unresolved = journal.unresolved()
    assert len(unresolved) == 1
    assert unresolved[0]["dispatch_ok"] is True
    assert unresolved[0]["verified"] is None
    assert unresolved[0]["outcome"] == "dispatch_unknown", (
        "a returned ADB command is not evidence the game accepted the action, so "
        "the outcome stays unknown until a fresh observation verifies it"
    )
    assert unresolved[0]["dispatch_unknown"] is True


def test_an_irreversible_action_left_unresolved_is_flagged_for_reconciliation(tmp_path):
    journal = ActionJournal(tmp_path / "journal.jsonl")
    journal.note_intent("a1", "TAP_MULAI")
    journal.note_dispatched("a1", "TAP_MULAI", ok=True)
    journal.note_intent("a2", "SERVE_CUSTOMER")
    journal.note_dispatched("a2", "SERVE_CUSTOMER", ok=True)
    journal.note_verified("a2", "SERVE_CUSTOMER", verified=True, reason="card disappeared")

    blocking = journal.unresolved_irreversible()
    assert [e["action_id"] for e in blocking] == ["a1"], (
        "only the irreversible gesture needs reconciliation before continuing; a "
        "serve can simply be re-observed"
    )


def test_a_resolved_action_drops_out_of_the_unresolved_set(tmp_path):
    journal = ActionJournal(tmp_path / "journal.jsonl")
    journal.note_intent("a1", "TAP_MULAI")
    journal.note_dispatched("a1", "TAP_MULAI", ok=True)
    journal.note_verified("a1", "TAP_MULAI", verified=True, reason="clock visible")

    assert journal.unresolved() == []
    assert journal.unresolved_irreversible() == []


def test_a_torn_final_line_is_counted_not_silently_dropped(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = ActionJournal(path)
    journal.note_intent("a1", "SERVE_CUSTOMER")
    # A crash mid-write leaves a half line.
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 1.0, "action_id": "a2", "sta')

    records = journal.records()
    assert journal.corrupt_lines == 1
    assert len(records) == 1, "the parseable records must still be returned"
    assert journal.unresolved()[0]["action_id"] == "a1"


def test_a_missing_journal_reads_as_empty_rather_than_raising(tmp_path):
    journal = ActionJournal(tmp_path / "never-written.jsonl")
    assert journal.records() == []
    assert journal.unresolved() == []
