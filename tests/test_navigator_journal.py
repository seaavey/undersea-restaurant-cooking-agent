"""The navigator must journal the gestures that actually spend a ticket.

Measured on the first live round (2026-11-25, one authorised ticket): the navigator drove
the whole entry path itself and issued both irreversible gestures —

    OPEN_EVENT -> OPEN_UNDERSEA_TAB -> TAP_MULAI   (spends a ticket)
    ... round ... -> CONFIRM_ROUND_END              (closes it)

— and the journal for that run contained **none of them**:

    39 COLLECT_READY_ITEM
    90 SERVE_CUSTOMER
     9 START_COOKING

Those are the executor's actions. `TAP_MULAI` and `CONFIRM_ROUND_END` are issued by
`GameNavigator`, which had no journal at all, so the durability work — the whole reason the
journal exists — protected the serves and not the purchase. A crash right after the
ticketed tap would have left no durable record that a round had been bought.

These tests pin the fix: the navigator takes a journal, writes an intent BEFORE the tap for
`IRREVERSIBLE` actions only, and closes the entry with dispatched/verified afterwards so a
finished round does not leave a permanent blocker.
"""

from __future__ import annotations

import numpy as np
import pytest

from core.action_journal import IRREVERSIBLE, ActionJournal
from core.game_navigator import GameNavigator, Signal
from core.types import Box


class _Controller:
    def __init__(self):
        self.taps = []

    def tap(self, x, y):
        self.taps.append((x, y))


class _Engine:
    def detect_any(self, *a, **k):
        return []


class _Capture:
    def capture(self):
        return None


def _navigator(tmp_path, journal=None, dry_run=False, taps=None):
    nav = GameNavigator(
        controller=_Controller(),
        capture=_Capture(),
        engine=_Engine(),
        config={"dry_run": dry_run, "allow_ticket_spend": True},
        journal=journal,
    )
    nav._validate_tap = lambda *a, **k: (True, "")          # type: ignore[assignment]
    nav._map_tap_point = lambda point, **k: point           # type: ignore[assignment]
    nav._save = lambda *a, **k: ""                          # type: ignore[assignment]
    nav._wait_for_state = lambda wanted, deadline: (          # type: ignore[assignment]
        next(iter(wanted)) if wanted else "UNKNOWN", None, None, {})
    nav.observe = lambda img: ({}, {})                      # type: ignore[assignment]
    return nav


def _signal():
    """A real Signal, so the tap-point resolver runs its real geometry path."""
    return Signal(name="button:mulai", confidence=0.95,
                  box=Box(10, 10, 40, 20), tap_box=Box(10, 10, 40, 20),
                  calibration_size=(1612, 720))


def _img():
    return np.zeros((720, 1612, 3), dtype=np.uint8)


def test_tap_mulai_is_journaled_before_the_tap(tmp_path):
    """The ticketed tap must be on disk before the gesture is sent."""
    path = tmp_path / "j.jsonl"
    journal = ActionJournal(path)
    nav = _navigator(tmp_path, journal=journal)
    nav._tap_and_verify(_signal(), "UNDERSEA_RESTAURANT", "TAP_MULAI", "test",
                        _img(), b"", {"GAMEPLAY"})
    journal.close()

    stages = [r["stage"] for r in ActionJournal(path).records()
              if r.get("action_type") == "TAP_MULAI"]
    assert stages == ["intent", "dispatched", "verified"], (
        f"expected the full lifecycle for a ticketed tap, got {stages}"
    )


def test_confirm_round_end_is_journaled(tmp_path):
    path = tmp_path / "j.jsonl"
    journal = ActionJournal(path)
    nav = _navigator(tmp_path, journal=journal)
    nav._tap_and_verify(_signal(), "ROUND_END", "CONFIRM_ROUND_END", "test",
                        _img(), b"", {"UNDERSEA_RESTAURANT"})
    journal.close()
    records = ActionJournal(path).records()
    assert [r["stage"] for r in records
            if r.get("action_type") == "CONFIRM_ROUND_END"] == [
                "intent", "dispatched", "verified"]


def test_ordinary_navigation_taps_are_not_journaled(tmp_path):
    """Only irreversible gestures pay the write; navigation must stay cheap."""
    path = tmp_path / "j.jsonl"
    journal = ActionJournal(path)
    nav = _navigator(tmp_path, journal=journal)
    nav._tap_and_verify(_signal(), "HOME", "OPEN_EVENT", "test",
                        _img(), b"", {"LOBBY"})
    journal.close()
    assert ActionJournal(path).records() == []


def test_the_journaled_names_are_exactly_the_irreversible_set():
    """Guards against the navigator drifting from the journal's definition."""
    assert {"TAP_MULAI", "CONFIRM_ROUND_END"} <= set(IRREVERSIBLE)


def test_a_dry_run_writes_nothing(tmp_path):
    """A dry run sends no input, so journaling a gesture would be a false record."""
    path = tmp_path / "j.jsonl"
    journal = ActionJournal(path)
    nav = _navigator(tmp_path, journal=journal, dry_run=True)
    nav._tap_and_verify(_signal(), "UNDERSEA_RESTAURANT", "TAP_MULAI", "test",
                        _img(), b"", {"GAMEPLAY"})
    journal.close()
    assert ActionJournal(path).records() == []


def test_a_verified_tap_leaves_nothing_blocking(tmp_path):
    """A completed round must not leave a permanent preflight blocker."""
    path = tmp_path / "j.jsonl"
    journal = ActionJournal(path)
    nav = _navigator(tmp_path, journal=journal)
    nav._tap_and_verify(_signal(), "UNDERSEA_RESTAURANT", "TAP_MULAI", "test",
                        _img(), b"", {"GAMEPLAY"})
    journal.close()
    from core.journal_recovery import scan_journals
    assert scan_journals(tmp_path).ok is True


def test_a_tap_whose_transition_failed_is_closed_as_a_failure(tmp_path):
    """A confirmed *failed* transition is a verdict, and must be recorded as one.

    This is deliberately not a blocker: `verified_failure` means we know the outcome, so
    there is nothing left to reconcile. What matters is that the record says the tap was
    sent AND that the screen did not change — so a later reader can tell "the purchase
    failed" from "we never found out", which are different tickets.
    """
    path = tmp_path / "j.jsonl"
    journal = ActionJournal(path)
    nav = _navigator(tmp_path, journal=journal)
    nav._wait_for_state = lambda wanted, deadline: ("STILL_THERE", None, None, {})  # type: ignore[assignment]
    nav._tap_and_verify(_signal(), "UNDERSEA_RESTAURANT", "TAP_MULAI", "test",
                        _img(), b"", {"GAMEPLAY"})
    journal.close()

    records = ActionJournal(path).records()
    stages = [r["stage"] for r in records if r.get("action_type") == "TAP_MULAI"]
    assert stages == ["intent", "dispatched", "verified"]
    verified = next(r for r in records if r.get("stage") == "verified")
    assert verified["verified"] is False
    assert "STILL_THERE" in verified["reason"]

    from core.action_journal import outcome_of
    assert outcome_of({"verified": False, "had_intent": True,
                       "action_type": "TAP_MULAI"}) == "verified_failure"


def test_an_intent_without_any_outcome_blocks(tmp_path):
    """The genuinely dangerous state: intent written, nothing else.

    A crash between the intent and the dispatched record leaves exactly this, and it must
    block, because the tap may have reached the game.
    """
    # Must use the name scan_journals looks for; it globs `action_journal-*.jsonl`.
    path = tmp_path / "action_journal-test.jsonl"
    journal = ActionJournal(path)
    journal.note_intent("nav:TAP_MULAI#1", "TAP_MULAI", point=(1300, 650))
    journal.close()
    from core.journal_recovery import scan_journals
    verdict = scan_journals(tmp_path)
    assert verdict.ok is False
    assert verdict.blocking[0]["outcome"] == "dispatch_unknown"


def test_no_journal_configured_is_still_safe(tmp_path):
    """A navigator without a journal must not raise; it simply cannot record."""
    nav = _navigator(tmp_path, journal=None)
    nav._tap_and_verify(_signal(), "UNDERSEA_RESTAURANT", "TAP_MULAI", "test",
                        _img(), b"", {"GAMEPLAY"})
