"""Startup reconciliation: refuse to buy a round while a tap is unreconciled.

Why this is a separate module
-----------------------------
`ActionJournal` can classify an unresolved action, but a classifier that nothing
calls protects nothing. The journal is written by the executor and read by — until
now — nobody, so a process that died after tapping `Mulai` would leave a durable
record that no code ever looked at, and the next `play` started by buying another
round.

This module is the caller. It runs as a preflight gate, before any navigation and
before any ticket is spent, and it answers one question: *is there an irreversible
gesture from an earlier run that may already have reached the game?*

Policy
------
* An unresolved irreversible action from a previous run **blocks** a live start.
  The operator must reconcile it explicitly (with a fresh observation) or archive
  the journal. Nothing retries automatically and nothing is silently forgotten.
* A journal written by *this* process is ignored, so a run never blocks itself.
* Reversible actions never block: repeating a serve costs one wasted gesture.
* A corrupt/torn line is reported and counted, never guessed at — and a journal
  that ends in a torn line still blocks, because the torn record could be the
  dispatch record of an irreversible tap.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .action_journal import IRREVERSIBLE, ActionJournal, outcome_of


@dataclass
class RecoveryVerdict:
    """What the preflight found, and whether a live start may proceed."""

    blocking: list[dict[str, Any]] = field(default_factory=list)
    advisory: list[dict[str, Any]] = field(default_factory=list)
    journals_scanned: int = 0
    corrupt_lines: int = 0
    torn_tail: bool = False

    @property
    def ok(self) -> bool:
        return not self.blocking

    def summary(self) -> dict[str, Any]:
        by_outcome: dict[str, int] = {}
        for entry in self.blocking + self.advisory:
            key = entry.get("outcome", "unknown")
            by_outcome[key] = by_outcome.get(key, 0) + 1
        return {
            "ok": self.ok,
            "blocking_irreversible": [e.get("action_id") for e in self.blocking],
            "advisory_reversible": len(self.advisory),
            "unresolved_by_outcome": by_outcome,
            "journals_scanned": self.journals_scanned,
            "corrupt_lines": self.corrupt_lines,
            "torn_tail": self.torn_tail,
        }

    def describe(self) -> str:
        if self.ok and not self.advisory:
            return "journal preflight: clean"
        lines = []
        if self.blocking:
            lines.append(
                f"journal preflight: {len(self.blocking)} IRREVERSIBLE gesture(s) from an "
                f"earlier run are unresolved and may already have reached the game.")
            for entry in self.blocking:
                lines.append(
                    f"  - {entry.get('action_id')} ({entry.get('action_type')}): "
                    f"outcome={entry.get('outcome')}")
            lines.append("  A live start is refused until these are reconciled against a")
            lines.append("  fresh observation. Inspect with:")
            lines.append("    .venv/bin/python main.py journal --list")
            lines.append("  then, after looking at the game screen:")
            lines.append("    .venv/bin/python main.py journal --reconcile <action_id> \\")
            lines.append("        --observed {round_started|no_round} --reason '...'")
        if self.advisory:
            lines.append(
                f"journal preflight: {len(self.advisory)} reversible action(s) were "
                f"interrupted; they are safe to repeat and do not block.")
        if self.corrupt_lines:
            lines.append(
                f"journal preflight: {self.corrupt_lines} corrupt line(s) skipped in "
                f"{self.journals_scanned} journal(s)")
        return "\n".join(lines)


def _has_torn_tail(path: Path) -> bool:
    """True when the file's last line is not valid JSON.

    A torn tail is the signature of a write interrupted by a crash. It matters
    even when the torn record would have been reversible, because we cannot read
    what it was.
    """
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            if size == 0:
                return False
            fh.seek(max(0, size - 4096))
            tail = fh.read()
    except OSError:
        return False
    last = tail.rstrip(b"\n").rsplit(b"\n", 1)[-1]
    if not last.strip():
        return False
    try:
        json.loads(last.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return True
    return False


def scan_journals(journal_dir: Path, *, current_run_id: str | None = None,
                  exclude_paths: set[Path] | None = None) -> RecoveryVerdict:
    """Reconcile every earlier journal in `journal_dir`.

    `current_run_id` (or `exclude_paths`) keeps the live process from blocking on
    the journal it is itself writing.
    """
    verdict = RecoveryVerdict()
    if not journal_dir.exists():
        return verdict
    excluded = {p.resolve() for p in (exclude_paths or set())}
    paths = sorted(journal_dir.glob("action_journal-*.jsonl"))
    for path in paths:
        if path.resolve() in excluded:
            continue
        if current_run_id and current_run_id in path.name:
            continue
        verdict.journals_scanned += 1
        if _has_torn_tail(path):
            verdict.torn_tail = True
        journal = ActionJournal(path)
        entries = journal.unresolved()
        verdict.corrupt_lines += journal.corrupt_lines
        for entry in entries:
            if entry.get("action_type") in IRREVERSIBLE:
                # A torn tail can hide the *dispatch* record of an irreversible
                # action whose intent survived, so escalate to possibly-sent.
                if verdict.torn_tail and entry.get("outcome") == "not_dispatched":
                    entry["outcome"] = "dispatch_unknown"
                entry["journal"] = path.name
                verdict.blocking.append(entry)
            else:
                verdict.advisory.append(entry)
    return verdict


def reconcile_action(path: Path, action_id: str, *, observed: bool, reason: str) -> dict[str, Any]:
    """Close one unresolved action with an operator's fresh-observation verdict."""
    journal = ActionJournal(path)
    return journal.reconcile(action_id, observed=observed, reason=reason)


def find_action(journal_dir: Path, action_id: str) -> Path | None:
    """Locate the journal containing `action_id`, so the CLI needn't ask."""
    if not journal_dir.exists():
        return None
    for path in sorted(journal_dir.glob("action_journal-*.jsonl"), reverse=True):
        journal = ActionJournal(path)
        if any(e.get("action_id") == action_id for e in journal.unresolved()):
            return path
    return None


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


__all__ = [
    "RecoveryVerdict",
    "find_action",
    "reconcile_action",
    "scan_journals",
    "stamp",
]
