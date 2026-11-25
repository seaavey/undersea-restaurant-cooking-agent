# Serve verification: ground truth without inventing it

The agent can report how many serves it **believed**, not how many the game
**awarded**. Over 45 saved rounds the round logs contain 1474 `after_frame`
verification checks against 98 `recapture` retries, and a large share of the
per-customer verdicts are `card_disappeared` — where "served" and "expired at
that instant" are the same pixels. Ranking rounds on that number is exactly what
`AGENTS.md` forbids.

Measuring precision and recall therefore needs human labels. This directory
holds the tooling for that; it contains **no labels**.

## Workflow

```sh
# 1. pair every SERVE_CUSTOMER action with the frames to compare
.venv/bin/python tools/pair_serve_evidence.py \
    --events logs/rounds/play_round_events-<stamp>-<pid>.jsonl \
    --screenshots logs/capture/navigator/<stamp> \
    --out logs/labels/workitems.jsonl

#    (or --frames logs/recordings/<rec>/frames.jsonl for a recording with real
#     presentation timestamps)

# 2. a human fills in `label` + `evidence_frames` on the items they can judge,
#    leaving the rest "unscored". Editing is plain JSONL.

# 3. score the agent against those labels
.venv/bin/python tools/evaluate_serve_labels.py logs/labels/labels.jsonl \
    --events logs/rounds/play_round_events-<stamp>-<pid>.jsonl \
    --json-out logs/reports/serve_accuracy.json
```

## What the label set is allowed to say

| label        | means                                        | needs evidence                      |
| ------------ | -------------------------------------------- | ----------------------------------- |
| `success`    | a human saw the ordered item leave the card  | >= 2 distinct frames (before+after) |
| `expired`    | the card went away because the order ran out | >= 2 distinct frames                |
| `not_served` | the customer left without being served       | >= 1 frame                          |
| `ambiguous`  | the frames genuinely cannot separate the two | none                                |
| `unscored`   | not judged                                   | none                                |

`success` and `expired` are separate labels a human chooses between, never
inferred from "the card is gone". There is deliberately no `confirmed_success`:
pixels cannot produce one, and a label that implies more evidence than exists is
how a fabricated benchmark starts.

## What the report refuses to do

- **Annotator `agent`** is rejected: the agent's own verdict is not evidence.
- **A label stronger than its evidence** is rejected (see the table above), and
  the failing line number is named.
- **All-`unscored`** input prints `ABSENT GROUND TRUTH, not 0% accuracy`. An
  empty dataset is not a zero.
- **A sample below 20 comparisons** still prints its rates but adds a warning
  that they must not be quoted as performance.

## What is reported

The cross-tab is keyed by **human label** (rows) with the **agent's bucket** as
columns, because the two directions answer different questions:

- `precision` — of the serves the agent claimed, how many a human confirmed;
- `recall` — of the serves a human confirmed, how many the agent claimed;
- `ambiguity_rate` — how often the pixels genuinely could not decide;
- `unknown_but_success` / `_expired` / `_not_served` — agent conservatism, which
  is not an error and must not be charged as one.

Matching is by `(round, customer)`, never by action index: a re-plan can drop an
action and shift every later index by one.

## The verifier has no "failure" verdict, and that shapes every number

The agent's bucket is one of two values, not three:

- `probable_success` — the verification frame showed the change the action
  intended;
- `unknown` — it did not.

There is no `probable_failure`. The pixels can show a card still present, but
they cannot show that a gesture which left the process definitely never landed,
so claiming failure would be claiming more than the evidence supports. The
columns of the cross-tab are therefore `probable_success` and `unknown` only.

Two consequences, which a reader of the report must hold onto:

1. **Recall is bounded by construction.** "Of the serves a human confirmed, how
   many did the agent claim" can be depressed by caution alone. A low recall
   with a high precision is the verifier being careful, not being wrong.
2. **Precision is the number that can genuinely be wrong.** "Of the serves the
   agent claimed, how many a human confirmed" is the false-positive rate, and
   that is the one that costs a customer.

`unknown_but_success` counts the first case explicitly, so conservatism is
visible as conservatism rather than being silently folded into a miss.

`tests/test_serve_metric_arithmetic.py` validates this arithmetic against
confusion matrices built by hand — including the two failure modes a single
"accuracy" figure hides: a verifier that claims everything (recall 1.0,
precision 0.33) and one that claims nothing (precision undefined, recall 0.0).
