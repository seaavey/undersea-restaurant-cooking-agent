"""Reconcile agent serve counters into units that can actually be compared.

The 2026-11-23 round reported "46 served" against a game tally of 40, and the
gap was never attributable. Part of the reason is that four different things
were being added together:

    serve actions planned        an Action object the planner produced
    gestures dispatched          an input that actually reached the device
    verification checks          one frame comparison (a retry is a *second* check)
    verified serves              an action whose check passed
    unique customers             distinct customer ids that received food

This module keeps them apart and produces the one comparison that is
meaningful: verified serves vs the game's own *items served* counter.

What is NOT asserted here
-------------------------
`CustomerLedger` never claims a serve the evidence does not support. A verify
that passed on a `card disappeared` observation proves the card left; it does
not prove the item was consumed (an order that timed out in the same tick looks
identical). That is why the classification below distinguishes
``card_disappeared`` from ``count_decreased`` and why the reconciliation report
carries a ``weak_proofs`` count instead of silently folding both into
"confirmed".
"""

from __future__ import annotations

from dataclasses import dataclass, field


#: Verification reasons, strongest first. A count decrease proves the dish left
#: the order; a vanished card proves only that the card is gone.
STRONG_PROOF = "count_decreased"
WEAK_PROOF = "card_disappeared"


def classify_verify_reason(reason: str) -> str:
    """Bucket a `serve_verify` reason into a proof strength."""
    text = (reason or "").lower()
    if "count decreased" in text:
        return STRONG_PROOF
    if "disappeared" in text:
        return WEAK_PROOF
    if "no matching item decrease" in text:
        return "no_decrease"
    if "confidence below threshold" in text:
        return "low_confidence"
    if "no card delta" in text:
        return "no_card"
    return "other"


@dataclass
class ServeCounters:
    """Counts kept in their own units, never summed across units.

    Every field is incremented by exactly one event kind, so a reader can tell
    which number a claim came from.
    """

    planned: int = 0             # SERVE_CUSTOMER actions the planner produced
    dispatched: int = 0          # gestures that reached the device
    suppressed: int = 0          # duplicate-guard rejections (no gesture)
    checks: int = 0              # every serve_verify record
    first_checks: int = 0        # checks on the first attempt
    retries: int = 0             # checks after a first failure
    verified_ok: int = 0         # actions whose final verdict was success
    verified_fail: int = 0       # actions whose final verdict was failure
    strong_proofs: int = 0       # accepted on a count decrease
    weak_proofs: int = 0         # accepted on a vanished card
    rejected_checks: int = 0     # individual failing checks

    def as_dict(self) -> dict[str, int]:
        return {
            "serve_actions_planned": self.planned,
            "serve_gestures_dispatched": self.dispatched,
            "serve_gestures_suppressed": self.suppressed,
            "verification_checks": self.checks,
            "verification_first_checks": self.first_checks,
            "verification_retries": self.retries,
            "verified_serves": self.verified_ok,
            "verified_failures": self.verified_fail,
            "accepted_on_count_decrease": self.strong_proofs,
            "accepted_on_card_disappeared": self.weak_proofs,
            "rejected_checks": self.rejected_checks,
        }


@dataclass
class CustomerLedger:
    """Per-customer outcome, so "unique customers" is countable."""

    served: set[str] = field(default_factory=set)
    abandoned: set[str] = field(default_factory=set)
    #: Departures after a dispatched serve whose verdict was ambiguous. Not a
    #: walk-out count: the same frame proves neither delivery nor expiry.
    exits_ambiguous: set[str] = field(default_factory=set)
    served_count_by_customer: dict[str, int] = field(default_factory=dict)
    abandoned_events: int = 0
    exit_ambiguous_events: int = 0
    #: Every observed departure, from `customer_exit` records only. Old logs have
    #: no such records, so these stay 0 and the legacy buckets remain the only
    #: numbers — which is why they are reported side by side rather than merged.
    departures: int = 0
    departures_by_kind: dict[str, int] = field(default_factory=dict)
    ambiguous_fills: list[float] = field(default_factory=list)

    def note_serve(self, customer: str | None) -> None:
        if not customer:
            return
        self.served.add(customer)
        self.served_count_by_customer[customer] = \
            self.served_count_by_customer.get(customer, 0) + 1

    def note_abandoned(self, customer: str | None) -> None:
        self.abandoned_events += 1
        if customer:
            self.abandoned.add(customer)

    def note_exit_ambiguous(self, customer: str | None) -> None:
        self.exit_ambiguous_events += 1
        if customer:
            self.exits_ambiguous.add(customer)

    def note_departure(self, record: dict) -> None:
        """Fold one `customer_exit` record into the departure head count."""
        self.departures += 1
        kind = record.get("kind") or "unserved"
        self.departures_by_kind[kind] = self.departures_by_kind.get(kind, 0) + 1
        fill = record.get("deadline_fill")
        if kind == "ambiguous" and isinstance(fill, (int, float)):
            self.ambiguous_fills.append(float(fill))

    @property
    def unique_served(self) -> int:
        """Distinct slot ids that received food.

        This is NOT a customer count: slot ids are reused as customers leave, so
        the 2026-11-23 round served 46 items across only three slot ids. Any
        claim about "unique customers" must come from the game's own tally, and
        this property is named `slots_served` for that reason.
        """
        return len(self.served)

    @property
    def slots_served(self) -> int:
        return self.unique_served

    def as_dict(self) -> dict[str, object]:
        return {
            "slots_served": self.slots_served,
            "slots_abandoned": len(self.abandoned),
            "slots_exit_ambiguous": len(self.exits_ambiguous),
            "serve_events": sum(self.served_count_by_customer.values()),
            "abandon_events": self.abandoned_events,
            "exit_ambiguous_events": self.exit_ambiguous_events,
            "serves_per_slot": dict(sorted(self.served_count_by_customer.items())),
            "departures": self.departures,
            "departures_by_kind": dict(sorted(self.departures_by_kind.items())),
            "ambiguous_fill_median": (
                round(sorted(self.ambiguous_fills)[len(self.ambiguous_fills) // 2], 3)
                if self.ambiguous_fills else None),
            "ambiguous_near_expiry": sum(1 for f in self.ambiguous_fills if f <= 0.05),
            "note": ("slot ids are recycled between customers; these counts are "
                     "per slot, not per human customer. `departures` counts every "
                     "observed exit from the `customer_exit` records and is the "
                     "number to use for \"how many left\"; `abandon_events` still "
                     "means the unserved kind only, because logs written before the "
                     "split have no departure records at all"),
        }


class CounterReconciler:
    """Fold a round's event log into the counters, then compare to the game.

    Fed by the same records the JSONL already contains, so a reconciliation can be
    produced offline from an old log without re-running anything.
    """

    def __init__(self) -> None:
        self.counters = ServeCounters()
        self.ledger = CustomerLedger()
        self._pending_retry: str | None = None

    # ------------------------------------------------------------------ input
    def on_action(self, record: dict) -> None:
        action = record.get("action") or record
        atype = action.get("type") or action.get("action", {}).get("type")
        if atype != "SERVE_CUSTOMER":
            return
        # A batch serve is one action but several hand-overs; the counters stay
        # in "dishes served" units, so the batch size is the increment.
        serves = (action.get("params") or {}).get("serves") or []
        targets = [s for s in serves if isinstance(s, dict) and s.get("customer")] or [action]
        count = len(targets)
        self.counters.planned += count
        ok = record.get("ok")
        err = str(record.get("error") or "")
        if err == "duplicate tap suppressed":
            self.counters.suppressed += count
            return
        if record.get("dispatched") is False:
            # A refusal (forbidden word, geometry, unmapped point, no distinct
            # ready source) never reaches the device, so it is planned but not
            # dispatched and it did not fail *at the game*. Only an explicit
            # False excludes a record: logs written before `dispatched` existed
            # have no key at all, and treating missing as False would silently
            # rewrite the historical baseline.
            return
        self.counters.dispatched += count
        verdicts = record.get("serve_results") or []
        if verdicts:
            # Per-customer evidence beats the action-level verdict: a batch can
            # prove two cards and leave the third ambiguous.
            for verdict in verdicts:
                if verdict.get("ok"):
                    self.counters.verified_ok += 1
                    self.ledger.note_serve(verdict.get("customer"))
                else:
                    self.counters.verified_fail += 1
            return
        if ok is True:
            self.counters.verified_ok += count
            for target in targets:
                self.ledger.note_serve(target.get("customer") or action.get("customer"))
        elif ok is False:
            self.counters.verified_fail += count

    def on_verify(self, record: dict) -> None:
        self.counters.checks += 1
        source = record.get("source")
        ok = bool(record.get("ok"))
        if source == "after_frame":
            self.counters.first_checks += 1
        elif source == "recapture":
            self.counters.retries += 1
        if not ok:
            self.counters.rejected_checks += 1
            return
        kind = classify_verify_reason(str(record.get("reason") or ""))
        if kind == STRONG_PROOF:
            self.counters.strong_proofs += 1
        elif kind == WEAK_PROOF:
            self.counters.weak_proofs += 1

    def on_abandoned(self, record: dict) -> None:
        self.ledger.note_abandoned(record.get("customer"))

    def on_exit_ambiguous(self, record: dict) -> None:
        self.ledger.note_exit_ambiguous(record.get("customer"))

    def on_exit(self, record: dict) -> None:
        """One observed departure, carrying its own evidence.

        This is the record that answers "how many customers left": the legacy
        `customer_abandoned` event only fires for the unserved kind, and on a
        round where the agent drags at nearly every card that is almost none of
        them. Kept separate from the two legacy buckets so an old log without
        these records still replays exactly as before.
        """
        self.ledger.note_departure(record)

    def on_event(self, kind: str, record: dict) -> None:
        if kind == "action":
            self.on_action(record.get("result") or record)
        elif kind == "serve_verify":
            self.on_verify(record)
        elif kind == "customer_abandoned":
            self.on_abandoned(record)
        elif kind == "customer_exit_ambiguous":
            self.on_exit_ambiguous(record)
        elif kind == "customer_exit":
            self.on_exit(record)

    # ----------------------------------------------------------------- output
    def reconcile(self, game_items_served: int | None = None) -> dict[str, object]:
        """Compare the counters against the game's own tally.

        ``game_items_served`` must come from the results panel; when it is None
        the report says the comparison could not be made rather than inventing
        a match.
        """
        c = self.counters
        out: dict[str, object] = {
            "agent": c.as_dict(),
            "customers": self.ledger.as_dict(),
        }
        if game_items_served is None:
            out["comparison"] = {
                "game_items_served": None,
                "status": "not_available",
                "note": ("the results panel's value glyphs are not machine-readable "
                         "at their rendered size; read the saved crop"),
            }
            return out

        delta = c.verified_ok - int(game_items_served)
        # A verified serve is one dish handed over. The game counts items served.
        # They are the same unit *only if* every verified serve was one item, which
        # is why the weak proofs are surfaced next to the delta instead of folded
        # into it: a card that vanished may not have been served at all.
        out["comparison"] = {
            "game_items_served": int(game_items_served),
            "agent_verified_serves": c.verified_ok,
            "delta": delta,
            "explained_by_weak_proofs": bool(0 < delta <= c.weak_proofs),
            "status": "match" if delta == 0 else "discrepancy",
            "note": ("a non-zero delta is not automatically an over-count: "
                     "card_disappeared proofs cannot distinguish a serve from an "
                     "order that expired in the same tick"),
        }
        return out


__all__ = [
    "ServeCounters", "CustomerLedger", "CounterReconciler",
    "classify_verify_reason", "STRONG_PROOF", "WEAK_PROOF",
]
