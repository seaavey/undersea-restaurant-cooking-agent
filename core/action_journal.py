"""Durable action journal: distinguish "sent" from "landed" across a crash.

Why this exists
---------------
On 2026-11-23 attempt 1 tapped ``Mulai`` (irreversible, ticketed) and the
process died ~1 s later inside the post-tap verification path
(``cv2.error: !buf.empty()``). Because nothing durable recorded that a gesture
had already been *sent*, the only evidence that a round had been purchased was
a console log, and the ticket could not be accounted for from the run's own
artifacts.

The rule this module enforces: an irreversible gesture is written down **before**
it is dispatched, and its outcome is written down after. A process that finds an
intent with no outcome must treat that action as *unknown* — never as "never
happened" (which would repeat it) and never as success (which would hide it).

Lifecycle recorded per action
-----------------------------
An intent is flushed before dispatch. A crash can leave only the intent even
when input reached the device. Dispatched means the gesture call returned.
Visual change is intermediate evidence. Semantic events carry a serve verdict
without promoting probable or unknown results into confirmed delivery.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4


#: Actions whose dispatch cannot be undone by re-observing. Repeating one of
#: these without reconciliation risks spending a resource twice.
IRREVERSIBLE = frozenset({"TAP_MULAI", "CONFIRM_ROUND_END"})


class ActionJournal:
    """Append-only, fsync'd record of gesture intents and their outcomes.

    The journal is deliberately dumb: one JSON object per line, no rewrite, no
    in-place edit. A torn last line (crash mid-write) is tolerated on read and
    reported as ``corrupt_lines`` rather than silently dropped.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.corrupt_lines = 0

    # --------------------------------------------------------------- writing
    def _append(self, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, separators=(",", ":")) + "\n"
        # O_APPEND + fsync so the intent survives a SIGKILL right after dispatch.
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            payload = line.encode("utf-8")
            if os.write(fd, payload) != len(payload):
                raise OSError("short action journal write")
            os.fsync(fd)
        finally:
            os.close(fd)

    def note_intent(self, action_id: str, action_type: str, **extra: Any) -> None:
        """Record that a gesture is about to be dispatched. Call BEFORE the tap."""
        self._append({"ts": time.time(), "action_id": action_id,
                      "action_type": action_type, "stage": "intent", **extra})

    def note_dispatched(self, action_id: str, action_type: str, ok: bool,
                        **extra: Any) -> None:
        """Record that the gesture call returned. Call immediately AFTER it.

        ``ok`` describes the *shell invocation*, not the game. A ``True`` here
        means the command did not raise; it is never evidence the game acted.
        """
        self._append({"ts": time.time(), "action_id": action_id,
                      "action_type": action_type, "stage": "dispatched",
                      "dispatch_ok": ok, **extra})

    def note_dispatch_uncertain(self, action_id: str, action_type: str,
                                error: str = "", **extra: Any) -> None:
        """Record that the gesture call raised: the input's fate is unknown.

        This is the boundary a crash-after-tap used to lose. It is deliberately
        distinct from "not dispatched" because the command may have reached the
        device before the exception.
        """
        self._append({"ts": time.time(), "action_id": action_id,
                      "action_type": action_type, "stage": "dispatch_uncertain",
                      "error": error, **extra})

    def note_verified(self, action_id: str, action_type: str, verified: bool,
                      reason: str = "", **extra: Any) -> None:
        """Record a fresh-observation verdict for this action."""
        self._append({"ts": time.time(), "action_id": action_id,
                      "action_type": action_type, "stage": "verified",
                      "verified": verified, "reason": reason, **extra})

    def note_visual(self, action_id: str, action_type: str, changed: bool,
                    reason: str) -> None:
        self._append({"ts": time.time(), "action_id": action_id,
                      "action_type": action_type, "stage": "visual",
                      "changed": changed, "reason": reason})

    def note_semantic(self, action_id: str, action_type: str, outcome: str,
                      reason: str) -> None:
        self._append({"ts": time.time(), "action_id": action_id,
                      "action_type": action_type, "stage": "semantic",
                      "outcome": outcome, "reason": reason})

    def recovery_blocker(self) -> str | None:
        """Fail closed on ambiguous ticket gestures or damaged history."""
        paths = set(self.path.parent.glob("action_journal-*.jsonl"))
        paths.add(self.path)
        for path in sorted(paths):
            journal = ActionJournal(path)
            pending = journal.unresolved_irreversible()
            if journal.corrupt_lines:
                return f"{path.name}: {journal.corrupt_lines} malformed journal record(s)"
            if pending:
                return f"{path.name}: unresolved {pending[0]['action_type']} ({pending[0]['action_id']})"
        return None

    def tap_irreversible(self, action_type: str, tap, x: int, y: int) -> str:
        action_id = self.begin_irreversible(action_type, point=(x, y))
        try:
            tap(x, y)
        except Exception as exc:
            self.note_dispatch_uncertain(action_id, action_type, error=str(exc))
            raise
        self.note_dispatched(action_id, action_type, ok=True)
        return action_id

    def begin_irreversible(self, action_type: str, **extra: Any) -> str:
        """Serialize the history check and durable intent across CLI processes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with (self.path.parent / "action_journal.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            blocker = self.recovery_blocker()
            if blocker:
                raise RuntimeError(f"recovery required before input: {blocker}")
            action_id = uuid4().hex
            self.note_intent(action_id, action_type, **extra)
            # Persist the filename as well as its contents before any input.
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return action_id

    # --------------------------------------------------------------- reading
    def records(self) -> list[dict[str, Any]]:
        self.corrupt_lines = 0
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        for raw in self.path.read_bytes().splitlines(keepends=True):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
                if (not raw.endswith(b"\n") or not isinstance(rec, dict)
                        or any(not isinstance(rec.get(key), str) or not rec[key]
                               for key in ("action_id", "action_type", "stage"))):
                    raise ValueError("invalid action journal record")
                out.append(rec)
            except (ValueError, UnicodeError):
                # A crash can tear the final line. Count it; never guess its content.
                self.corrupt_lines += 1
        return out

    def unresolved(self) -> list[dict[str, Any]]:
        """Actions that never reached a verified verdict.

        Each entry carries an ``outcome`` from `outcome_of`, which is the field
        a restart must branch on. ``dispatch_unknown`` is kept for callers that
        only care whether the gesture's fate is unknown.
        """
        by_id: dict[str, dict[str, Any]] = {}
        for rec in self.records():
            aid = rec.get("action_id")
            if not aid:
                continue
            entry = by_id.setdefault(aid, {
                "action_id": aid,
                "action_type": rec.get("action_type", ""),
                "had_intent": False,
                "had_dispatch": False,
                "dispatch_uncertain": False,
                "dispatch_ok": None,
                "verified": None,
                "effect_observed": False,
            })
            stage = rec.get("stage")
            if entry["action_type"] != rec["action_type"]:
                self.corrupt_lines += 1
                continue
            if stage == "intent":
                entry["had_intent"] = True
            elif stage == "dispatched":
                entry["had_dispatch"] = True
                entry["dispatch_ok"] = rec.get("dispatch_ok")
                if rec.get("changed") is True:
                    entry["effect_observed"] = True
            elif stage == "dispatch_uncertain":
                entry["dispatch_uncertain"] = True
            elif stage in {"visual", "verified"}:
                entry["effect_observed"] |= rec.get("changed") is True
                if stage == "verified" and (entry["action_type"] != "SERVE_CUSTOMER"
                                            or rec.get("reconciled") is True):
                    verdict = rec.get("verified")
                    if (not isinstance(verdict, bool) or not entry["had_intent"]
                            or (not entry["had_dispatch"] and not entry["dispatch_uncertain"]
                                and rec.get("reconciled") is not True)
                            or (entry["verified"] is not None and entry["verified"] != verdict)):
                        self.corrupt_lines += 1
                        continue
                    entry["verified"] = verdict
                    entry["reason"] = rec.get("reason", "")
            elif stage == "semantic":
                outcome = rec.get("outcome")
                if (not entry["had_intent"] or not entry["had_dispatch"]
                        or outcome not in ("confirmed_success", "confirmed_failure",
                                           "probable_success", "unknown", "expired")
                        or entry.get("semantic_outcome", outcome) != outcome):
                    self.corrupt_lines += 1
                    continue
                entry["semantic_outcome"] = outcome
                entry["reason"] = rec.get("reason", "")
                if outcome in {"confirmed_success", "confirmed_failure"}:
                    entry["verified"] = outcome == "confirmed_success"

        pending = []
        for entry in by_id.values():
            if entry["verified"] is not None:
                continue
            entry["outcome"] = outcome_of(entry)
            entry["dispatch_unknown"] = entry["outcome"] == "dispatch_unknown"
            pending.append(entry)
        return pending

    def unresolved_irreversible(self) -> list[dict[str, Any]]:
        """Unresolved actions that must not be silently re-issued.

        Includes intent-only records because the process could have died
        immediately after dispatch.
        """
        return [e for e in self.unresolved() if e.get("action_type") in IRREVERSIBLE]

    # ------------------------------------------------------- reconciliation
    def reconcile(self, action_id: str, *, observed: bool, reason: str = "",
                  require_fresh_observation: bool = True) -> dict[str, Any]:
        """Close an unresolved action with a fresh-observation verdict.

        This is the only sanctioned way to resolve an uncertain irreversible
        gesture. It refuses to close anything when
        ``require_fresh_observation`` is set and the caller cannot show one, so
        an operator cannot mark a ticketed tap "fine" without looking at the
        game. Returns the closed entry.
        """
        entry = next((e for e in self.unresolved() if e.get("action_id") == action_id), None)
        if entry is None:
            return {"action_id": action_id, "resolved": False,
                    "reason": "no unresolved action with that id"}
        if require_fresh_observation and not observed:
            return {"action_id": action_id, "resolved": False,
                    "reason": "a fresh game observation is required to reconcile",
                    "outcome": entry.get("outcome")}
        self.note_verified(action_id, entry.get("action_type", ""), verified=bool(observed),
                           reason=reason, reconciled=True)
        return {"action_id": action_id, "resolved": True, "verified": bool(observed),
                "reason": reason}

    def summary(self) -> dict[str, Any]:
        """Counts per outcome class, plus what still needs reconciliation."""
        counts: dict[str, int] = {}
        pending = self.unresolved()
        for entry in pending:
            key = entry.get("outcome", "unknown")
            counts[key] = counts.get(key, 0) + 1
        needs = [e["action_id"] for e in pending if e["action_type"] in IRREVERSIBLE]
        return {"unresolved_by_outcome": counts,
                "irreversible_needing_reconciliation": needs,
                "corrupt_lines": self.corrupt_lines}


def outcome_of(entry: dict[str, Any]) -> str:
    """Classify one journal entry by available evidence.

    Precedence is by strength of evidence: a verdict beats an observation, which
    beats a dispatch attempt, which beats an intent alone.
    """
    if entry.get("verified") is True:
        return "verified_success"
    if entry.get("verified") is False:
        return "verified_failure"
    if entry.get("semantic_outcome"):
        return entry["semantic_outcome"]
    if entry.get("effect_observed"):
        return "effect_observed"
    if entry.get("had_dispatch") or entry.get("dispatch_uncertain") or entry.get("had_intent"):
        return "dispatch_unknown"
    return "unknown"


__all__ = ["ActionJournal", "IRREVERSIBLE", "outcome_of"]
