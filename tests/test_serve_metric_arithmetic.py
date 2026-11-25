"""Ground truth is absent, so validate the *metric arithmetic* instead.

No human labels exist yet (52 work items, 0 labels), so precision and recall cannot
be measured. What CAN be checked is whether the evaluator computes them correctly —
a wrong table direction silently reports plausible numbers, which is worse than
reporting none. These tests build confusion matrices by hand, state the arithmetic
independently, and require the evaluator to agree.

The tables are literal and small enough to verify by eye:

    rows    = what the human said     (success / expired / not_served / ambiguous)
    columns = what the agent claimed  (probable_success / unknown)

Note what is absent from the column set: the agent never claims a *failure*. The
pixels can show a card still present, but cannot show that a gesture definitely did
not land, so the verifier's only two claims are "it probably worked" and "I do not
know". That asymmetry is why recall is bounded by construction and why precision is
the number that can actually be wrong.
"""

from __future__ import annotations

import pytest

from core.serve_annotation import (
    AGENT_CLAIMED_SUCCESS,
    Annotation,
    accuracy_report,
    compare,
)


def ann(customer: str, label: str, round_id: str = "r1", action_ts: float = 0.0) -> Annotation:
    return Annotation(round=round_id, customer=customer, item="fries", action_index=0,
                      action_ts=action_ts, label=label)


def verify_event(customer: str, ok: bool, round_id: str = "r1", ts: float = 0.0) -> dict:
    """A serve_verify event in the shape `_agent_claim` actually reads."""
    return {"kind": "serve_verify", "customer": customer, "round": round_id,
            "ts": ts, "ok": ok, "source": "after_frame"}


# ----------------------------------------------------------- the arithmetic
def test_precision_and_recall_on_a_hand_built_table():
    """A table the reader can verify without trusting the code.

                      agent: probable_success   agent: unknown
    human: success              8                   2
    human: not_served           1                   0

    precision = 8 / (8+1) = 0.889   of what the agent claimed, how much was right
    recall    = 8 / (8+2) = 0.800   of what truly happened, how much was found
    """
    table = {"success": {AGENT_CLAIMED_SUCCESS: 8, "unknown": 2},
             "not_served": {AGENT_CLAIMED_SUCCESS: 1}}
    report = accuracy_report({"comparisons": 11, "table": table})

    assert report["agent_claimed_success"] == 9, "column sum, not a row lookup"
    assert report["human_confirmed_total"] == 10, "row sum"
    assert report["human_confirmed_of_those"] == 8
    assert report["precision"] == pytest.approx(8 / 9)
    assert report["recall"] == pytest.approx(8 / 10)


def test_a_perfect_verifier_scores_one_and_one():
    table = {"success": {AGENT_CLAIMED_SUCCESS: 20}}
    report = accuracy_report({"comparisons": 20, "table": table})
    assert report["precision"] == 1.0
    assert report["recall"] == 1.0


def test_a_verifier_that_claims_everything_has_high_recall_low_precision():
    """The failure mode a single 'accuracy' number would hide."""
    table = {"success": {AGENT_CLAIMED_SUCCESS: 10},
             "not_served": {AGENT_CLAIMED_SUCCESS: 10},
             "expired": {AGENT_CLAIMED_SUCCESS: 10}}
    report = accuracy_report({"comparisons": 30, "table": table})
    assert report["recall"] == pytest.approx(1.0), "it found every real success"
    assert report["precision"] == pytest.approx(10 / 30), "but claimed three times too much"


def test_a_silent_verifier_has_no_precision_and_zero_recall():
    """The opposite failure mode, also hidden by a single number."""
    table = {"success": {"unknown": 10}, "not_served": {"unknown": 10}}
    report = accuracy_report({"comparisons": 20, "table": table})
    assert report["agent_claimed_success"] == 0
    assert report["precision"] is None, "no claim means precision is undefined, not 1.0"
    assert report["recall"] == pytest.approx(0.0)


def test_below_the_sample_floor_rates_are_flagged_not_quoted():
    table = {"success": {AGENT_CLAIMED_SUCCESS: 3}, "not_served": {"unknown": 1}}
    report = accuracy_report({"comparisons": 4, "table": table})
    assert report["sample_sufficient"] is False
    assert "floor" in report["note"]
    # The number is still computed; it is labelled untrustworthy rather than hidden.
    assert report["precision"] == pytest.approx(1.0)


def test_ambiguity_rate_is_a_row_property_of_human_labels():
    table = {"ambiguous": {"unknown": 8}, "success": {AGENT_CLAIMED_SUCCESS: 2}}
    report = accuracy_report({"comparisons": 10, "table": table})
    assert report["ambiguity_rate"] == pytest.approx(0.8)


def test_zero_comparisons_yields_none_not_zero():
    report = accuracy_report({"comparisons": 0, "table": {}})
    assert report["precision"] is None and report["recall"] is None, (
        "no data must read as 'unknown', never as a 0 % score"
    )


def test_unknown_but_success_separates_conservatism_from_error():
    """A human-resolved success the verifier called unknown is caution, not a miss."""
    table = {"success": {"unknown": 5, AGENT_CLAIMED_SUCCESS: 5}}
    report = accuracy_report({"comparisons": 10, "table": table})
    assert report["unknown_but_success"] == 5
    assert report["precision"] == pytest.approx(1.0), (
        "the unknown cases must not be charged as false positives"
    )


# ------------------------------------------------------- compare() wiring
def test_compare_matches_on_customer_and_round():
    annotations = [ann("c1", "success"), ann("c2", "not_served")]
    events = [verify_event("c1", True), verify_event("c2", True)]
    out = compare(annotations, events)
    assert out["comparisons"] == 2
    assert out["table"]["success"][AGENT_CLAIMED_SUCCESS] == 1
    # The agent claimed success on a serve a human saw fail: a false positive.
    assert out["table"]["not_served"][AGENT_CLAIMED_SUCCESS] == 1


def test_an_agent_failure_claim_never_occurs_by_design():
    """`ok is not True` maps to unknown, never to a failure claim."""
    out = compare([ann("c1", "not_served")], [verify_event("c1", False)])
    assert out["table"]["not_served"] == {"unknown": 1}
    assert AGENT_CLAIMED_SUCCESS not in out["table"]["not_served"]


def test_compare_records_an_annotation_with_no_agent_claim_as_unmatched():
    annotations = [ann("c1", "success"), ann("c9", "success")]
    out = compare(annotations, [verify_event("c1", True)])
    assert out["comparisons"] == 1
    assert [u["customer"] for u in out["unmatched"]] == ["c9"]


def test_compare_prefers_the_nearest_action_timestamp():
    """A customer can be served twice; the label must attach to the right attempt."""
    annotations = [ann("c1", "not_served", action_ts=100.0)]
    events = [verify_event("c1", True, ts=10.0),
              verify_event("c1", False, ts=100.5)]
    out = compare(annotations, events)
    assert out["table"]["not_served"] == {"unknown": 1}, (
        "the label at ts=100 must match the event at ts=100.5, not the one at ts=10"
    )


def test_compare_states_how_it_matched():
    out = compare([ann("c1", "success")], [verify_event("c1", True)])
    assert out["matched_by"] in ("round+customer", "customer (no round id in events)")


def test_an_empty_dataset_reports_zero_comparisons():
    out = compare([], [])
    assert out["comparisons"] == 0
    report = accuracy_report(out)
    assert report["precision"] is None and report["recall"] is None
