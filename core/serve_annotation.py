"""Serve-verification annotation schema, validation, and accuracy reporting.

Why this exists
---------------
The agent can currently tell you how many serves it *believed*, not how many the
game awarded. Over 45 saved rounds the verify log shows 1474 `after_frame` checks
against 98 `recapture` retries, and a large share of the per-customer verdicts are
`card_disappeared` — "served" and "expired at that instant" are the same pixels.
Ranking rounds on that number is exactly what this project forbids.

So the ground truth has to come from a human looking at frames. This module
provides the container and the arithmetic; it deliberately does **not** invent a
single label.

The rule that shapes the schema
-------------------------------
An annotation may only assert what a human could see. That is why:

* `success` requires the annotator to have seen the item leave the card AND to
  record which frame pair proved it (`evidence_frames`);
* `expired` and `success` are never inferred from "the card is gone" — they are
  separate, mutually exclusive labels a human chooses between, and `ambiguous` is
  the honest default when the frames cannot separate them;
* `unscored` exists so an annotator can decline rather than guess;
* validation rejects an annotation whose label is stronger than its evidence.

Schema (one JSON object per line, `labels.jsonl` next to a recording)
--------------------------------------------------------------------
    {
      "schema": "serve-annotation/1",
      "round": "play_round_events-20261124-151735-200387",
      "customer": "customer_slot_0",
      "item": "burger",                  # or null when the card showed no item
      "action_index": 12,                # position of the SERVE_CUSTOMER action
      "action_ts": 1795508279.19,        # ts of the action event
      "label": "success",                # success|expired|not_served|ambiguous|unscored
      "evidence_frames": ["0021", "0022"],  # frame ids a human actually compared
      "annotator": "human",              # never "agent" for ground truth
      "notes": "burger icon gone on 0022, card still present",
      "game_reported": null              # only if a results panel was read
    }

Usage
-----
    .venv/bin/python tools/evaluate_serve_labels.py labels.jsonl \\
        --events logs/rounds/play_round_events-....jsonl

The report always separates *what the agent claimed* from *what is known*, and it
refuses to print an accuracy number when the labelled sample is too small to mean
anything.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA = "serve-annotation/1"

#: The only labels a human may assign. There is no `confirmed_success` because
#: pixels cannot produce one; `success` already means "a human saw the item leave".
LABELS = ("success", "expired", "not_served", "ambiguous", "unscored")

#: Labels that may carry no frame evidence, because they assert nothing.
EVIDENCE_FREE = frozenset({"unscored", "ambiguous"})

#: Labels whose meaning includes the disappearance of the card, and which therefore
#: REQUIRE the annotator to name the frames that separated them.
CARD_GONE_LABELS = frozenset({"success", "expired"})

#: Below this, a rate is reported as "insufficient sample" rather than a number.
MIN_SAMPLE_FOR_RATE = 20


@dataclass
class Annotation:
    round: str
    customer: str
    item: str | None
    action_index: int
    action_ts: float
    label: str
    evidence_frames: list[str] = field(default_factory=list)
    annotator: str = "human"
    notes: str = ""
    game_reported: int | None = None
    schema: str = SCHEMA

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "round": self.round,
            "customer": self.customer,
            "item": self.item,
            "action_index": self.action_index,
            "action_ts": self.action_ts,
            "label": self.label,
            "evidence_frames": list(self.evidence_frames),
            "annotator": self.annotator,
            "notes": self.notes,
            "game_reported": self.game_reported,
        }


class AnnotationError(ValueError):
    """An annotation that claims more than its evidence supports."""


def validate(record: Mapping[str, Any]) -> Annotation:
    """Validate one annotation, raising `AnnotationError` on an unsupported claim.

    Validation is deliberately strict: a weak label silently promoted here would
    become a fabricated ground truth in every later report.
    """
    if record.get("schema") not in (None, SCHEMA):
        raise AnnotationError(f"unknown schema {record.get('schema')!r}")
    label = str(record.get("label") or "").strip()
    if label not in LABELS:
        raise AnnotationError(f"label {label!r} not in {LABELS}")
    for key in ("round", "customer"):
        if not str(record.get(key) or "").strip():
            raise AnnotationError(f"missing {key}")
    annotator = str(record.get("annotator") or "human")
    if annotator == "agent":
        raise AnnotationError(
            "ground truth must be human-labelled; the agent's own verdict is not evidence")

    frames = record.get("evidence_frames") or []
    if not isinstance(frames, list):
        raise AnnotationError("evidence_frames must be a list")
    frames = [str(f) for f in frames]

    if label not in EVIDENCE_FREE and not frames:
        raise AnnotationError(
            f"label {label!r} asserts an outcome but names no evidence_frames")
    if label in CARD_GONE_LABELS and len(set(frames)) < 2:
        raise AnnotationError(
            f"label {label!r} separates a serve from an expiry, which needs at least "
            f"a before and an after frame; got {frames}")

    item = record.get("item")
    return Annotation(
        round=str(record["round"]),
        customer=str(record["customer"]),
        item=None if item in (None, "") else str(item),
        action_index=int(record.get("action_index") or 0),
        action_ts=float(record.get("action_ts") or 0.0),
        label=label,
        evidence_frames=frames,
        annotator=annotator,
        notes=str(record.get("notes") or ""),
        game_reported=(None if record.get("game_reported") is None
                       else int(record["game_reported"])),
    )


def load(path: str | Path) -> list[Annotation]:
    """Load and validate a labels file. One bad line fails loudly."""
    out: list[Annotation] = []
    for lineno, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            out.append(validate(json.loads(raw)))
        except AnnotationError as exc:
            raise AnnotationError(f"{path}:{lineno}: {exc}") from exc
    return out


def save(path: str | Path, annotations: Iterable[Annotation]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as fh:
        for ann in annotations:
            fh.write(json.dumps(ann.as_dict(), separators=(",", ":")) + "\n")
    return p


# ------------------------------------------------------------------ evaluation
#: The agent's verdict buckets, as they appear in `serve_verify` events.
AGENT_CLAIMED_SUCCESS = "probable_success"
AGENT_UNKNOWN = ("card_disappeared", "unchanged", "low_confidence", "none")


def _agent_claim(event: Mapping[str, Any]) -> tuple[str, str]:
    """The agent's own claim for one serve_verify event: (bucket, evidence)."""
    if event.get("ok") is True:
        return AGENT_CLAIMED_SUCCESS, str(event.get("evidence") or "")
    return "unknown", str(event.get("evidence") or "")


def compare(annotations: list[Annotation],
            events: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Cross-tab human labels against the agent's claims.

    Matching is by (round, customer) and, when both sides carry it, the action's
    timestamp within a tolerance — never by index, because a re-plan can drop an
    action and shift every later index by one.
    """
    claims: dict[tuple[str, str], list[tuple[str, str, float]]] = {}
    for ev in events:
        if ev.get("kind") != "serve_verify":
            continue
        rnd = str(ev.get("round") or ev.get("round_id") or "")
        customer = str(ev.get("customer") or "")
        if not customer:
            continue
        bucket, evidence = _agent_claim(ev)
        claims.setdefault((rnd, customer), []).append(
            (bucket, evidence, float(ev.get("ts") or 0.0)))

    # A round name may be absent from the event stream; fall back to customer-only
    # matching and say so, rather than silently reporting zero comparisons.
    matched_by_round = any(rnd for rnd, _ in claims)
    table: dict[str, dict[str, int]] = {lab: {} for lab in LABELS}
    per_label: dict[str, int] = {lab: 0 for lab in LABELS}
    comparisons = 0
    unmatched: list[dict[str, Any]] = []
    for ann in annotations:
        key = (ann.round, ann.customer) if matched_by_round else ("", ann.customer)
        bucket, evidence = "no_agent_claim", ""
        candidates = claims.get(key) or []
        if candidates:
            if ann.action_ts:
                candidates = sorted(candidates, key=lambda c: abs(c[2] - ann.action_ts))
            bucket, evidence, _ts = candidates[0]
        if bucket == "no_agent_claim":
            unmatched.append({"round": ann.round, "customer": ann.customer,
                              "label": ann.label, "why": "no serve_verify event"})
            continue
        comparisons += 1
        per_label[ann.label] += 1
        row = table[ann.label]
        row[bucket] = row.get(bucket, 0) + 1

    return {
        "comparisons": comparisons,
        "matched_by": "round+customer" if matched_by_round else "customer (no round id in events)",
        "labels": {lab: n for lab, n in per_label.items() if n},
        "table": {lab: row for lab, row in table.items() if row},
        "unmatched": unmatched,
    }


def accuracy_report(crosstab: Mapping[str, Any]) -> dict[str, Any]:
    """Turn a cross-tab into the numbers an engineer actually needs.

    The table is keyed by HUMAN label (rows) with the agent's bucket as columns, so
    "how many did the agent claim" is a column sum, not a row lookup. Getting that
    backwards silently reports the row total instead of the claim total.

    Reported separately, because collapsing them is how a metric starts lying:

    * `precision` — of the serves the agent claimed, how many a human confirmed;
    * `recall` — of the serves a human confirmed, how many the agent claimed;
    * `ambiguity_rate` — how often the pixels genuinely could not decide;
    * `unknown_but_success` — claims of "unknown" that a human resolved as success,
      i.e. verifier conservatism, not verifier error.
    """
    table = crosstab.get("table") or {}
    n = crosstab.get("comparisons", 0)

    def column(bucket: str) -> int:
        """Total across every human label for one agent bucket."""
        return sum(int(row.get(bucket, 0)) for row in table.values())

    def row_total(label: str) -> int:
        """Total annotations carrying one human label."""
        return sum(int(v) for v in (table.get(label) or {}).values())

    # Rows are HUMAN labels; columns are the agent's buckets. Both directions are
    # needed and confusing them is how this report first went wrong.
    claimed_success = column(AGENT_CLAIMED_SUCCESS)      # agent said "success"
    human_success = row_total("success")                 # human said "success"
    agreed = int((table.get("success") or {}).get(AGENT_CLAIMED_SUCCESS, 0))

    out: dict[str, Any] = {
        "comparisons": n,
        "sample_sufficient": n >= MIN_SAMPLE_FOR_RATE,
        "agent_claimed_success": claimed_success,
        "human_confirmed_of_those": agreed,
        "human_confirmed_total": human_success,
        "ambiguity_rate": (row_total("ambiguous") / n) if n else None,
        "unknown_but_success": int((table.get("success") or {}).get("unknown", 0)),
        "unknown_but_expired": int((table.get("expired") or {}).get("unknown", 0)),
        "unknown_but_not_served": int((table.get("not_served") or {}).get("unknown", 0)),
    }
    if n == 0:
        out["precision"] = None
        out["recall"] = None
        return out
    out["precision"] = (agreed / claimed_success) if claimed_success else None
    out["recall"] = (agreed / human_success) if human_success else None
    if not out["sample_sufficient"]:
        out["note"] = (f"{n} comparisons is below the {MIN_SAMPLE_FOR_RATE}-sample floor; "
                       f"rates are reported but must not be quoted as performance")
    return out


__all__ = [
    "SCHEMA", "LABELS", "MIN_SAMPLE_FOR_RATE", "Annotation", "AnnotationError",
    "validate", "load", "save", "compare", "accuracy_report",
]
