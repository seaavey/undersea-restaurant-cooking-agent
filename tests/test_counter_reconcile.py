"""Counter reconciliation and score-panel observability (Phases 4-5).

The strongest test here replays the *real* 2026-11-23 event log through
`CounterReconciler` and asserts it reproduces every number the published
forensics reported: 51 planned, 50 dispatched, 1 suppressed, 63 checks,
46 verified, 4 failures, 17 rejected checks, 10 abandonment events.

That pins the reconciliation logic to evidence rather than to my arithmetic. It
is skipped (not faked) when the log is absent, since the log is gitignored.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from core.counter_reconcile import (
    STRONG_PROOF,
    WEAK_PROOF,
    CounterReconciler,
    classify_verify_reason,
)
from core.score_reader import ROW_Y, read_results_panel

REPO = Path(__file__).resolve().parents[1]


def _round_log(name: str) -> Path:
    """Locate a saved round log in either layout.

    Run artefacts moved into per-kind subdirectories (`logs/rounds/`). Logs
    written before that move still sit in the `logs/` root, and both are
    gitignored, so neither layout is guaranteed to exist on a fresh clone.
    """
    for candidate in (REPO / "logs" / "rounds" / name, REPO / "logs" / name):
        if candidate.exists():
            return candidate
    return REPO / "logs" / "rounds" / name       # absent: caller's skipif fires


REAL_LOG = _round_log("play_round_events-20261123-182401-73173.jsonl")
REAL_END_FRAME = REPO / "logs" / "capture" / "navigator" / "20261123-182403" / \
    "003_round_end_CONFIRM_ROUND_END.png"
REAL_PLAY_FRAME = REPO / "logs" / "capture" / "navigator" / "20261123-182403" / \
    "002_gameplay_confirmed_TAP_MULAI.png"


# ============================================================ proof classification
def test_a_count_decrease_is_a_strong_proof():
    assert classify_verify_reason("customer_slot_1 pizza count decreased") == STRONG_PROOF


def test_a_vanished_card_is_only_a_weak_proof():
    """A card can vanish because the order expired, not because we served it."""
    assert classify_verify_reason("customer_slot_0 card disappeared") == WEAK_PROOF


def test_card_disappearance_does_not_increment_verified_serve_counter():
    r = CounterReconciler()
    r.on_event("action", _action(ok=False, error="ambiguous card disappearance"))
    r.on_event("serve_verify", {
        "customer": "c0", "ok": False, "source": "after_frame",
        "outcome": "unknown", "reason": "c0 card disappeared; serve outcome ambiguous",
    })
    assert r.counters.verified_ok == 0
    assert r.counters.weak_proofs == 0


def test_a_rejection_reason_is_classified_as_no_decrease():
    reason = "customer_slot_2 card has no matching item decrease"
    assert classify_verify_reason(reason) == "no_decrease"


def test_an_unrecognised_reason_is_not_promoted():
    assert classify_verify_reason("something entirely new") == "other"


# ================================================== counters stay in their own units
def _action(customer="c0", item="burger", ok=True, error=""):
    return {"action": {"type": "SERVE_CUSTOMER", "customer": customer, "item": item},
            "ok": ok, "error": error}


def test_a_suppressed_gesture_is_not_counted_as_a_dispatch():
    r = CounterReconciler()
    r.on_event("action", _action(ok=False, error="duplicate tap suppressed"))

    assert r.counters.planned == 1
    assert r.counters.dispatched == 0
    assert r.counters.suppressed == 1
    assert r.counters.verified_fail == 0, (
        "a suppressed gesture did not fail at the game; it never happened"
    )


def test_a_refused_batch_is_planned_but_not_dispatched():
    """A safety refusal never reaches the device, so it is not a dispatch."""
    r = CounterReconciler()
    r.on_event("action", {
        "action": {"type": "SERVE_CUSTOMER", "customer": "c0", "item": "burger",
                   "params": {"serves": [{"customer": "c0", "item": "burger"},
                                         {"customer": "c1", "item": "soda"}]}},
        "ok": False, "error": "drag path crosses forbidden region", "dispatched": False,
    })

    assert r.counters.planned == 2
    assert r.counters.dispatched == 0
    assert r.counters.verified_fail == 0, (
        "a refused gesture did not fail at the game; it never happened"
    )


def test_a_record_without_a_dispatched_field_still_counts_as_dispatched():
    """Logs written before `dispatched` existed must keep their baseline."""
    r = CounterReconciler()
    r.on_event("action", {"action": {"type": "SERVE_CUSTOMER", "customer": "c0",
                                     "item": "burger"},
                          "ok": False, "error": "target region unchanged (delta 0.3)"})

    assert r.counters.dispatched == 1
    assert r.counters.verified_fail == 1


def test_a_retry_is_a_second_check_not_a_second_serve():
    r = CounterReconciler()
    r.on_event("action", _action())
    r.on_event("serve_verify", {"customer": "c0", "ok": False, "source": "after_frame",
                                "reason": "c0 card has no matching item decrease"})
    r.on_event("serve_verify", {"customer": "c0", "ok": True, "source": "recapture",
                                "reason": "c0 burger count decreased"})

    assert r.counters.checks == 2
    assert r.counters.first_checks == 1
    assert r.counters.retries == 1
    assert r.counters.rejected_checks == 1
    assert r.counters.strong_proofs == 1
    assert r.counters.verified_ok == 1


def test_checks_and_actions_are_never_summed_into_one_number():
    r = CounterReconciler()
    r.on_event("action", _action())
    for _ in range(2):
        r.on_event("serve_verify", {"customer": "c0", "ok": True, "source": "after_frame",
                                    "reason": "c0 burger count decreased"})
    d = r.counters.as_dict()
    assert d["serve_actions_planned"] == 1
    assert d["verification_checks"] == 2
    assert d["verified_serves"] == 1


# ======================================================== customer-vs-slot honesty
def test_slot_counts_are_not_reported_as_customer_counts():
    r = CounterReconciler()
    for _ in range(5):
        r.on_event("action", _action(customer="customer_slot_0"))
    d = r.ledger.as_dict()
    assert d["slots_served"] == 1
    assert d["serve_events"] == 5
    assert "note" in d and "recycled" in d["note"]


def test_abandon_events_and_abandoned_slots_are_distinct():
    r = CounterReconciler()
    for _ in range(3):
        r.on_event("customer_abandoned", {"customer": "customer_slot_0"})
    d = r.ledger.as_dict()
    assert d["slots_abandoned"] == 1
    assert d["abandon_events"] == 3


def test_ambiguous_exits_never_inflate_the_abandoned_count():
    """A replay must not read the verifier's doubt as a walk-out.

    `customer_exit_ambiguous` is a departure after a dispatched serve the pixels
    could not confirm. It stays in its own bucket, because folding it into
    `abandoned` is what reported 24 walk-outs on a round where 23 of them landed
    within a second of a drag to that same slot.
    """
    r = CounterReconciler()
    r.on_event("customer_abandoned", {"customer": "customer_slot_0"})
    for _ in range(4):
        r.on_event("customer_exit_ambiguous", {"customer": "customer_slot_1"})
    d = r.ledger.as_dict()
    assert d["abandon_events"] == 1
    assert d["slots_abandoned"] == 1
    assert d["exit_ambiguous_events"] == 4
    assert d["slots_exit_ambiguous"] == 1


def test_the_departure_head_count_survives_a_zero_abandoned_round():
    """"abandoned: 0" must not be reported as "nobody left".

    Eight rounds on 2026-11-24 logged 98 departures and zero `abandoned`. The
    `customer_exit` records carry the head count, and the legacy buckets keep
    their old meaning so a log without these records replays unchanged.
    """
    r = CounterReconciler()
    r.on_event("customer_exit", {"customer": "s0", "kind": "ambiguous", "deadline_fill": 0.02})
    r.on_event("customer_exit", {"customer": "s1", "kind": "ambiguous", "deadline_fill": 0.40})
    r.on_event("customer_exit", {"customer": "s2", "kind": "delivered"})
    r.on_event("customer_exit", {"customer": "s0", "kind": "unserved"})
    d = r.ledger.as_dict()

    assert d["abandon_events"] == 0, "no legacy abandon events in this log"
    assert d["departures"] == 4, "but four customers demonstrably left"
    assert d["departures_by_kind"] == {"ambiguous": 2, "delivered": 1, "unserved": 1}
    assert d["ambiguous_near_expiry"] == 1, "only the 0.02 fill was about to expire"
    assert d["ambiguous_fill_median"] == 0.4


def test_a_log_without_departure_records_reports_zero_departures():
    """Old logs must not be back-filled with numbers they never contained."""
    r = CounterReconciler()
    r.on_event("customer_abandoned", {"customer": "s0"})
    d = r.ledger.as_dict()
    assert d["departures"] == 0, "no customer_exit records existed then"
    assert d["abandon_events"] == 1, "the legacy number still stands on its own"


# ============================================================ reconciliation output
def test_without_a_game_tally_the_report_says_not_available():
    r = CounterReconciler()
    r.on_event("action", _action())
    out = r.reconcile(game_items_served=None)
    assert out["comparison"]["status"] == "not_available"
    assert out["comparison"]["game_items_served"] is None


def test_a_matching_tally_is_reported_as_a_match():
    r = CounterReconciler()
    for _ in range(3):
        r.on_event("action", _action(customer="c"))
    out = r.reconcile(game_items_served=3)
    assert out["comparison"]["status"] == "match"
    assert out["comparison"]["delta"] == 0


def test_a_discrepancy_is_reported_without_being_forced_to_zero():
    r = CounterReconciler()
    for _ in range(5):
        r.on_event("action", _action(customer="c"))
        r.on_event("serve_verify", {"customer": "c", "ok": True,
                                    "source": "after_frame",
                                    "reason": "c card disappeared"})
    out = r.reconcile(game_items_served=3)
    assert out["comparison"]["status"] == "discrepancy"
    assert out["comparison"]["delta"] == 2
    assert out["comparison"]["explained_by_weak_proofs"] is True


# ================================================ replay of the real 2026-11-23 log
@pytest.mark.skipif(not REAL_LOG.exists(), reason="2026-11-23 round log not present")
def test_the_reconciler_reproduces_the_published_baseline_numbers():
    """Ground truth: docs/performance/post-gameplay-forensics.md sections 3 and 4."""
    r = CounterReconciler()
    with REAL_LOG.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            r.on_event(rec.get("kind", ""), rec)

    c = r.counters
    assert c.planned == 51, "SERVE_CUSTOMER actions"
    assert c.dispatched == 50, "gestures that reached the device"
    assert c.suppressed == 1, "the duplicate-guard rejection at t=58.64"
    assert c.checks == 63, "serve_verify records"
    assert c.first_checks == 50
    assert c.retries == 13
    assert c.verified_ok == 46
    assert c.verified_fail == 4, "the four permanently rejected serves"
    assert c.rejected_checks == 17
    assert c.strong_proofs == 16
    assert c.weak_proofs == 30
    assert c.strong_proofs + c.weak_proofs == c.verified_ok

    d = r.ledger.as_dict()
    assert d["serve_events"] == 46
    assert d["abandon_events"] == 10
    assert d["slots_served"] == 3, (
        "46 serves landed on only three slot ids: ids are recycled, so this is "
        "not a customer count"
    )

    out = r.reconcile(game_items_served=40)
    assert out["comparison"]["delta"] == 6
    assert out["comparison"]["status"] == "discrepancy"


# =============================================================== score-panel reader
@pytest.mark.skipif(not REAL_END_FRAME.exists(), reason="round-end frame not present")
def test_the_round_end_frame_yields_a_located_results_panel():
    import cv2

    reading = read_results_panel(cv2.imread(str(REAL_END_FRAME)))
    assert reading.found is True
    assert set(reading.rows) == set(ROW_Y)
    for name, row in reading.rows.items():
        assert row.present, f"{name} row should be present on the results card"
        assert row.digit_count >= 1
        assert row.value_box is not None


@pytest.mark.skipif(not REAL_END_FRAME.exists(), reason="round-end frame not present")
def test_the_reader_does_not_invent_a_score_it_cannot_read():
    """The values are unreadable at this glyph size, so `value` must stay None."""
    import cv2

    reading = read_results_panel(cv2.imread(str(REAL_END_FRAME)))
    assert reading.items_served is None, (
        "the value glyphs are not separable from the shipped templates; returning "
        "a number here would be a fabricated game score"
    )


@pytest.mark.skipif(not REAL_PLAY_FRAME.exists(), reason="gameplay frame not present")
def test_a_gameplay_frame_is_not_mistaken_for_the_results_panel():
    import cv2

    assert read_results_panel(cv2.imread(str(REAL_PLAY_FRAME))).found is False


def test_a_portrait_frame_is_refused():
    assert read_results_panel(np.zeros((1612, 720, 3), dtype=np.uint8)).found is False


def test_a_missing_frame_is_refused():
    assert read_results_panel(None).found is False
