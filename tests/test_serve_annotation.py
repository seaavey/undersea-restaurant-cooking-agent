"""The annotation container must refuse claims the pixels cannot support.

The agent's own `serve_verify` verdict can be `probable_success` or `unknown`; it
cannot produce ground truth. Over 45 saved rounds this is stark: 1474 `after_frame`
checks, 98 `recapture` retries, and a large share of per-customer verdicts are
`card_disappeared`, where "served" and "expired at that instant" are the same
pixels.

These tests pin the properties that keep the reporting honest:

* a label with an outcome claim must name the frames that produced it;
* `success` / `expired` need at least a before and an after frame, because
  separating them is precisely what one frame cannot do;
* the agent may never be the annotator of record;
* `unscored` is a real state and must not be counted as 0 % accuracy;
* a small sample is reported with a warning rather than presented as performance;
* cross-tabulation matches per (round, customer), never per index.
"""

from __future__ import annotations

import json

import pytest

from core.serve_annotation import (LABELS, MIN_SAMPLE_FOR_RATE, Annotation,  # noqa: E402
                                   AnnotationError, accuracy_report, compare, load,
                                   save, validate)


def _rec(**over):
    base = {
        "schema": "serve-annotation/1",
        "round": "r1",
        "customer": "customer_slot_0",
        "item": "burger",
        "action_index": 3,
        "action_ts": 100.0,
        "label": "success",
        "evidence_frames": ["0010", "0011"],
        "annotator": "human",
        "notes": "",
        "game_reported": None,
    }
    base.update(over)
    return base


# ------------------------------------------------------------------ validation
def test_valid_success_annotation_round_trips(tmp_path):
    ann = validate(_rec())
    assert ann.label == "success"
    path = save(tmp_path / "labels.jsonl", [ann])
    assert load(path)[0].label == "success"
    assert json.loads(path.read_text().strip())["schema"] == "serve-annotation/1"


@pytest.mark.parametrize("label", ["success", "expired", "not_served"])
def test_outcome_labels_require_evidence_frames(label):
    with pytest.raises(AnnotationError, match="names no evidence_frames"):
        validate(_rec(label=label, evidence_frames=[]))


@pytest.mark.parametrize("label", ["success", "expired"])
def test_card_gone_labels_need_a_before_and_after_frame(label):
    """One frame cannot separate "served" from "expired at that instant"."""
    with pytest.raises(AnnotationError, match="before and an after frame"):
        validate(_rec(label=label, evidence_frames=["0011"]))
    # The same frame twice is still one frame.
    with pytest.raises(AnnotationError, match="before and an after frame"):
        validate(_rec(label=label, evidence_frames=["0011", "0011"]))


def test_the_agent_may_not_be_the_annotator():
    with pytest.raises(AnnotationError, match="human-labelled"):
        validate(_rec(annotator="agent"))


def test_unknown_label_is_rejected():
    with pytest.raises(AnnotationError, match="not in"):
        validate(_rec(label="confirmed_success"))


def test_unknown_schema_is_rejected():
    with pytest.raises(AnnotationError, match="unknown schema"):
        validate(_rec(schema="serve-annotation/0"))


@pytest.mark.parametrize("label", ["unscored", "ambiguous"])
def test_evidence_free_labels_do_not_need_frames(label):
    ann = validate(_rec(label=label, evidence_frames=[]))
    assert ann.label == label


def test_missing_customer_is_rejected():
    with pytest.raises(AnnotationError, match="missing customer"):
        validate(_rec(customer=""))


def test_load_fails_loudly_on_a_bad_line(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_text(json.dumps(_rec()) + "\n" +
                    json.dumps(_rec(label="success", evidence_frames=[])) + "\n")
    with pytest.raises(AnnotationError) as exc:
        load(path)
    assert ":2:" in str(exc.value), "the failing line number must be named"


# ---------------------------------------------------------------- comparison
def _event(customer, ok, evidence, ts=100.0, round_name="r1"):
    return {"kind": "serve_verify", "round": round_name, "customer": customer,
            "ok": ok, "evidence": evidence, "ts": ts, "item": "burger"}


def test_crosstab_separates_claim_from_truth():
    annotations = [
        validate(_rec(customer="c1", label="success")),
        validate(_rec(customer="c2", label="expired")),
        validate(_rec(customer="c3", label="success")),
    ]
    events = [
        _event("c1", True, "item_count_decreased"),
        _event("c2", True, "item_count_decreased"),
        _event("c3", False, "card_disappeared"),
    ]
    ct = compare(annotations, events)
    assert ct["comparisons"] == 3
    # The table is keyed by HUMAN label; the agent's bucket is the column.
    assert ct["table"]["success"]["probable_success"] == 1
    assert ct["table"]["success"]["unknown"] == 1
    assert ct["table"]["expired"]["probable_success"] == 1
    report = accuracy_report(ct)
    # c1 and c2 were claimed successes; c3's card vanished, so the agent said
    # "unknown" — it did not claim that one.
    assert report["agent_claimed_success"] == 2
    assert report["human_confirmed_of_those"] == 1, "c1 confirmed, c2 was an expiry"
    assert report["precision"] == pytest.approx(1 / 2)
    assert report["human_confirmed_total"] == 2
    assert report["recall"] == pytest.approx(1 / 2)


def test_unknown_claims_are_not_counted_as_precision_failures():
    """A conservative "unknown" that a human resolves as success is not an error."""
    annotations = [validate(_rec(customer="c1", label="success")),
                   validate(_rec(customer="c2", label="expired"))]
    events = [_event("c1", True, "item_count_decreased"),
              _event("c2", False, "card_disappeared")]
    report = accuracy_report(compare(annotations, events))
    assert report["agent_claimed_success"] == 1
    assert report["precision"] == pytest.approx(1.0), \
        "an unknown verdict must not be charged as a false positive"
    assert report["unknown_but_expired"] == 1


def test_sample_floor_is_enforced():
    annotations = [validate(_rec(customer=f"c{i}", label="success")) for i in range(3)]
    events = [_event(f"c{i}", True, "item_count_decreased") for i in range(3)]
    report = accuracy_report(compare(annotations, events))
    assert report["comparisons"] == 3
    assert report["sample_sufficient"] is False
    assert "below the" in report["note"]
    assert MIN_SAMPLE_FOR_RATE > 3


def test_zero_comparisons_yields_null_rates_not_zero():
    annotations = [validate(_rec(label="success"))]
    ct = compare(annotations, [])
    report = accuracy_report(ct)
    assert report["comparisons"] == 0
    assert report["precision"] is None and report["recall"] is None
    assert ct["unmatched"][0]["why"] == "no serve_verify event"


def test_matching_is_per_round_not_per_index():
    """A re-plan can drop an action and shift every later index by one."""
    annotations = [
        validate(_rec(round="r1", customer="c1", label="success", action_index=0)),
        validate(_rec(round="r2", customer="c1", label="expired", action_index=0)),
    ]
    events = [
        _event("c1", True, "item_count_decreased", round_name="r1"),
        _event("c1", False, "card_disappeared", round_name="r2"),
    ]
    ct = compare(annotations, events)
    assert ct["matched_by"] == "round+customer"
    assert ct["table"]["success"]["probable_success"] == 1
    assert ct["table"]["expired"]["unknown"] == 1


def test_customer_only_fallback_is_declared():
    annotations = [validate(_rec(customer="c1", label="success"))]
    events = [{"kind": "serve_verify", "customer": "c1", "ok": True,
               "evidence": "item_count_decreased"}]
    ct = compare(annotations, events)
    assert ct["matched_by"].startswith("customer")
    assert ct["comparisons"] == 1


def test_all_unscored_is_absent_ground_truth_not_zero_accuracy():
    annotations = [validate(_rec(label="unscored", evidence_frames=[])) for _ in range(5)]
    assert all(a.label == "unscored" for a in annotations)
    # `compare` is only ever called with scored rows by the CLI; scoring nothing
    # must not produce a 0% precision.
    report = accuracy_report(compare([], []))
    assert report["precision"] is None


def test_labels_constant_has_no_confirmed_success():
    assert "success" in LABELS
    assert not any("confirmed" in lab for lab in LABELS), \
        "pixels cannot produce a confirmed success; the label set must not imply one"
