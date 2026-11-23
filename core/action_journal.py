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
``intent``            prepared + safety-validated, about to be dispatched
``dispatched``        gesture call returned (does NOT mean the game reacted)
``dispatch_uncertain`` gesture call raised — the input may or may not have landed
``verified``          a fresh observation confirmed or refuted the effect

A successful ADB command is **not** evidence the game accepted the action: a
dispatch record only says the shell invocation returned. Only a ``verified``
record taken from a fresh observation may claim the game reacted.

Five outcome classes, in increasing strength (see `outcome_of`)
--------------------------------------------------------------
``not_dispatched``   intent with no dispatch attempt — safe to retry
``dispatch_unknown`` dispatch attempted, no verdict — never auto-repeat
``effect_observed``  the screen changed, but no verify verdict was recorded
``verified_success`` a fresh observation confirmed the intended effect
``verified_failure`` a fresh observation refuted it
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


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
            os.write(fd, line.encode("utf-8"))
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

    # --------------------------------------------------------------- reading
    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        for raw in self.path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                out.append(json.loads(raw))
            except json.JSONDecodeError:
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
            if stage == "intent":
                entry["had_intent"] = True
            elif stage == "dispatched":
                entry["had_dispatch"] = True
                entry["dispatch_ok"] = rec.get("dispatch_ok")
                if rec.get("changed") is True:
                    entry["effect_observed"] = True
            elif stage == "dispatch_uncertain":
                entry["dispatch_uncertain"] = True
            elif stage == "verified":
                entry["verified"] = rec.get("verified")
                entry["reason"] = rec.get("reason", "")
                if rec.get("changed") is True:
                    entry["effect_observed"] = True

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

        Includes ``dispatch_unknown`` (the input may have landed) and
        ``not_dispatched`` (it provably did not, but the caller still has to
        decide whether the surrounding goal is still valid).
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
        for entry in self.unresolved():
            key = entry.get("outcome", "unknown")
            counts[key] = counts.get(key, 0) + 1
        needs = [e["action_id"] for e in self.unresolved_irreversible()]
        return {"unresolved_by_outcome": counts,
                "irreversible_needing_reconciliation": needs,
                "corrupt_lines": self.corrupt_lines}


def outcome_of(entry: dict[str, Any]) -> str:
    """Classify one journal entry into the five outcome classes.

    Precedence is by strength of evidence: a verdict beats an observation, which
    beats a dispatch attempt, which beats an intent alone.
    """
    if entry.get("verified") is True:
        return "verified_success"
    if entry.get("verified") is False:
        return "verified_failure"
    if entry.get("effect_observed"):
        return "effect_observed"
    if entry.get("had_dispatch") or entry.get("dispatch_uncertain"):
        return "dispatch_unknown"
    if entry.get("had_intent"):
        return "not_dispatched"
    return "unknown"


__all__ = ["ActionJournal", "IRREVERSIBLE", "outcome_of"]
