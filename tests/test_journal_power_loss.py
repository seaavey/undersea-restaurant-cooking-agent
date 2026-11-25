"""Durability of the gesture lifecycle, and what each crash boundary loses.

The journal exists to answer one question after a crash: *may this irreversible
gesture have reached Android?* If the answer is "possibly" the action must never
be retried automatically, because a second ticketed tap spends a second ticket.

There are two distinct failure models and they give different answers:

process crash (SIGKILL / unhandled exception / OOM kill / watchdog reboot of the
service)
    The page cache survives. A record that `os.write` copied into the kernel is
    still readable after the process is gone, even without `fsync`. So every
    SIGKILL trial passes as long as the bytes reached write() — which is exactly
    why killing a writer proves nothing about `fsync`.

system crash / power loss (panic, hard reset, yanked USB on a device that loses
power, kernel bug)
    The page cache is gone. Only records that were `fsync`'d (or reached the disk
    through the filesystem's own commit interval) survive. A record that was only
    write()n can vanish.

So the durability question is: **which records must survive a power cut?**
The answer is every record that changes what a restart is allowed to do. That is
the intent (don't repeat an irreversible gesture) *and* the dispatched record (the
gesture actually went out, so "not_dispatched" is now a lie).

These tests model power loss at the Python level — the only records that "survive"
are the ones the writer declared durable — and then check what `outcome_of` says
about the remains. That is stricter than SIGKILL and it does not need root.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from core.action_journal import ActionJournal, outcome_of


class PowerLossModel:
    """Replays only the records a power cut would have preserved.

    Wraps a real journal file and keeps, per line, whether the writer forced it to
    disk. `surviving_text()` returns the file a system crash would have left.
    """

    def __init__(self, path: Path, durable_lines: list[bool]):
        self.path = path
        self.durable = durable_lines

    def surviving_records(self) -> list[dict]:
        out = []
        for line, durable in zip(self.path.read_text().splitlines(), self.durable):
            if durable:
                out.append(json.loads(line))
        return out

    def surviving_text(self) -> str:
        kept = []
        for line, durable in zip(self.path.read_text().splitlines(), self.durable):
            if durable:
                kept.append(line)
        return "\n".join(kept) + ("\n" if kept else "")


def journal_with_durability_tracking(tmp_path: Path) -> tuple[ActionJournal, list[bool]]:
    """A journal that records, per appended line, whether it was fsync'd."""
    j = ActionJournal(tmp_path / "journal.jsonl")
    flags: list[bool] = []
    real_append = j._append

    def tracked(record, durable=True):
        real_append(record, durable=durable)
        flags.append(bool(durable))

    j._append = tracked  # type: ignore[method-assign]
    return j, flags


def classify(records: list[dict]) -> dict[str, dict]:
    """Fold surviving records into per-action entries, as a restart would."""
    by_id: dict[str, dict] = {}
    for rec in records:
        aid = rec.get("action_id")
        if not aid:
            continue
        e = by_id.setdefault(aid, {
            "action_id": aid, "action_type": rec.get("action_type", ""),
            "had_intent": False, "had_dispatch": False,
            "dispatch_uncertain": False, "verified": None,
            "effect_observed": False, "dispatch_ok": None,
        })
        stage = rec.get("stage")
        if stage == "intent":
            e["had_intent"] = True
        elif stage == "dispatched":
            e["had_dispatch"] = True
            e["dispatch_ok"] = rec.get("dispatch_ok")
            if rec.get("changed") is True:
                e["effect_observed"] = True
        elif stage == "dispatch_uncertain":
            e["dispatch_uncertain"] = True
        elif stage == "verified":
            e["verified"] = rec.get("verified")
            if rec.get("changed") is True:
                e["effect_observed"] = True
    for e in by_id.values():
        e["outcome"] = outcome_of(e)
    return by_id


# --------------------------------------------------------------- the defect
def test_power_loss_after_the_tap_must_not_look_like_not_dispatched(tmp_path):
    """BOUNDARY 4-5: gesture reached Android, dispatch record not yet durable.

    Model the loss directly: the dispatched record is dropped, as a power cut
    would drop it if it had not been fsync'd. The intent survives. A restart must
    still refuse to treat the action as retryable, because the tap may have landed.
    """
    j, flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("mulai#1", "TAP_MULAI", point=(1300, 650))
    j.note_dispatched("mulai#1", "TAP_MULAI", ok=True)
    j.close()

    # A power cut keeps only the intent here; the dispatch record is lost.
    survived_records = [
        r for r in PowerLossModel(j.path, flags).surviving_records()
        if r.get("stage") != "dispatched"
    ]
    entry = classify(survived_records)["mulai#1"]

    assert entry["had_intent"] is True
    assert entry["had_dispatch"] is False
    assert entry["outcome"] != "not_dispatched", (
        "VIOLATION: an irreversible gesture that may have reached Android is "
        "classified not_dispatched, so a restart would repeat it and spend a "
        "second ticket"
    )
    assert entry["outcome"] == "dispatch_unknown"


def test_a_durable_dispatch_record_survives_and_is_reported(tmp_path):
    """The other half of the fix: the record itself must survive a power cut."""
    j, flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("mulai#9", "TAP_MULAI", point=(1300, 650))
    j.note_dispatched("mulai#9", "TAP_MULAI", ok=True)
    j.close()

    survived = classify(PowerLossModel(j.path, flags).surviving_records())
    entry = survived["mulai#9"]
    assert entry["had_dispatch"] is True, "an irreversible dispatch must be fsync'd"
    assert entry["outcome"] == "dispatch_unknown"   # sent, but no verdict yet


def test_reversible_dispatch_records_stay_cheap(tmp_path):
    """Ordinary telemetry must not pay for a duplicate fsync (~914 us each)."""
    j, flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("serve#1", "SERVE_CUSTOMER", point=(1, 2))
    j.note_dispatched("serve#1", "SERVE_CUSTOMER", ok=True)
    j.close()
    assert flags == [True, False], (
        "intent is always durable; a reversible dispatch record is not"
    )


def test_power_loss_before_the_tap_is_genuinely_not_dispatched(tmp_path):
    """BOUNDARY 1-2: intent durable, crash before any gesture call.

    A *reversible* action is the case where `not_dispatched` is honestly
    recoverable: repeating it costs one wasted gesture and nothing else.
    """
    j, flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("serve#2", "SERVE_CUSTOMER", point=(1300, 650))
    j.close()

    survived = classify(PowerLossModel(j.path, flags).surviving_records())
    entry = survived["serve#2"]
    assert entry["outcome"] == "not_dispatched"
    # ...and this one is genuinely safe to retry: no gesture ever went out, and
    # even if one had, repeating a serve is free.


def test_irreversible_intent_alone_is_ambiguous_so_it_is_never_retryable(tmp_path):
    """BOUNDARY 1-2 for an irreversible action: the journal cannot tell.

    "Crashed before the tap" and "the tap went out but its dispatch record was
    lost" leave identical journal contents, because the tap writes nothing local.
    Since those two worlds differ by one ticket, the only safe classification is
    `dispatch_unknown` — the action must be reconciled against a fresh observation
    rather than retried.
    """
    j, flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("mulai#3", "TAP_MULAI", point=(1300, 650))
    j.close()

    survived = classify(PowerLossModel(j.path, flags).surviving_records())
    entry = survived["mulai#3"]
    assert entry["had_intent"] is True
    assert entry["had_dispatch"] is False
    assert entry["outcome"] == "dispatch_unknown", (
        "an irreversible intent without a dispatch record must not be retryable"
    )

    # And the recovery API surfaces it as needing reconciliation.
    j2 = ActionJournal(j.path)
    assert [e["action_id"] for e in j2.unresolved_irreversible()] == ["mulai#3"]


def test_torn_last_line_is_counted_and_never_guessed(tmp_path):
    """BOUNDARY 8: a crash mid-write leaves a truncated line."""
    path = tmp_path / "journal.jsonl"
    path.write_text(
        '{"ts":1,"action_id":"a1","action_type":"TAP_MULAI","stage":"intent"}\n'
        '{"ts":2,"action_id":"a1","action_type":"TAP_MULAI","stage":"dispat'  # torn
    )
    j = ActionJournal(path)
    recs = j.records()
    assert len(recs) == 1, "the torn line must be dropped, not parsed leniently"
    assert j.corrupt_lines == 1, "the torn line must be counted and reported"
    # The dropped line was the dispatched record, so the action is unresolved.
    assert [e["action_id"] for e in j.unresolved()] == ["a1"]


def test_recovery_is_idempotent_across_repeated_runs(tmp_path):
    """Reconciliation must not depend on how many times recovery ran."""
    j, _flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("a1", "TAP_MULAI", point=(1, 2))
    j.note_dispatched("a1", "TAP_MULAI", ok=True)
    j.close()

    j2 = ActionJournal(j.path)
    first = j2.unresolved()
    second = j2.unresolved()
    assert [e["action_id"] for e in first] == [e["action_id"] for e in second]
    assert [e["outcome"] for e in first] == [e["outcome"] for e in second]


def test_a_persisted_dispatch_record_still_reports_dispatch_unknown(tmp_path):
    """The classification that must keep working: dispatch recorded, no verdict."""
    j, _flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("a1", "TAP_MULAI", point=(1, 2))
    j.note_dispatched("a1", "TAP_MULAI", ok=True)
    j.close()
    j2 = ActionJournal(j.path)
    assert j2.unresolved()[0]["outcome"] == "dispatch_unknown"
    assert len(j2.unresolved_irreversible()) == 1


def test_a_raised_gesture_is_uncertain_not_not_dispatched(tmp_path):
    """BOUNDARY 3: the gesture call raised; its fate is unknown."""
    j, _flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("a1", "TAP_MULAI", point=(1, 2))
    j.note_dispatch_uncertain("a1", "TAP_MULAI", error="AdbError: device offline")
    j.close()
    j2 = ActionJournal(j.path)
    assert j2.unresolved()[0]["outcome"] == "dispatch_unknown"


def test_reconcile_refuses_to_close_an_uncertain_action_without_evidence(tmp_path):
    """BOUNDARY 7: verification exists, but the operator has not looked yet."""
    j, _flags = journal_with_durability_tracking(tmp_path)
    j.note_intent("a1", "TAP_MULAI", point=(1, 2))
    j.note_dispatch_uncertain("a1", "TAP_MULAI", error="timeout")
    j.close()

    j2 = ActionJournal(j.path)
    refused = j2.reconcile("a1", observed=False)
    assert refused["resolved"] is False
    assert "fresh game observation" in refused["reason"]
    assert j2.unresolved(), "a refused reconciliation must not close the action"

    closed = j2.reconcile("a1", observed=True, reason="lobby visible, no round started")
    assert closed["resolved"] is True
    assert j2.unresolved() == []
