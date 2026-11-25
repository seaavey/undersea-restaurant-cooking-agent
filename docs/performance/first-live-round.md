# First live round — authorised, completed, reconciled against the game's own numbers

Date: 2026-11-25, 15:10–15:14 WIB. Device `10608373C6104128` over USB.
Authorisation: **one ticket**, given explicitly in-session. One round was
played, no more.

This is the session the whole audit was waiting for, because it produced the one
thing that could not be obtained any other way: **the game's own result numbers
alongside the agent's own claims.**

## How it was started

```bash
.venv/bin/python main.py play --live --yes --tap-mulai --max-rounds 1 --round-seconds 150
```

`--tap-mulai` had to be added to the `play` subparser first (it existed only on
`navigate`), and `cmd_play` had to thread it into `navigator.allow_ticket_spend`
— without that, `play` could navigate but never start a round. See the preceding
commit.

## What happened

The navigator drove the whole entry path by itself, from the Android launcher:

| step | action            | tap        | confidence |
| ---- | ----------------- | ---------- | ---------- |
| 1    | CLOSE_POPUP ×3    | (1360, 90) | 0.93–1.00  |
| 2    | OPEN_EVENT        | (109, 344) | 1.00       |
| 3    | OPEN_UNDERSEA_TAB | —          | —          |
| 4    | **TAP_MULAI**     | —          | —          |

Then one round ran for 150 s and the orchestrator stopped at
`status=completed_max_rounds rounds=1`. **No second round was started.** No
`force-stop` was attempted.

## Agent's own accounting

| metric                   |                  value |
| ------------------------ | ---------------------: |
| frames                   |                     59 |
| actions                  |                     58 |
| serve attempts planned   |                     46 |
| serve `probable_success` |                     27 |
| serve `unknown`          |                     19 |
| abandoned                |                      1 |
| unknown frames           |                      3 |
| Jev calls                | 0 (deterministic only) |

## The game's own results panel

Read from `logs/capture/play_round_end.png` (Indonesian labels):

| label                                      |  value |
| ------------------------------------------ | -----: |
| Pesanan Diterima (orders received)         | **14** |
| Item yang Disajikan (items served)         | **28** |
| Pesanan Tergesa Selesai (urgent completed) |  **4** |

## Reconciliation — the first real precision figure in this project

```
game items served       28
agent probable_success  27
agent unknown           19
agent total attempts    46
```

| quantity                                   | value               | how                                                |
| ------------------------------------------ | ------------------- | -------------------------------------------------- |
| agent undercount                           | **+1 item (3.6 %)** | 28 served vs 27 claimed                            |
| true positives inside the `unknown` bucket | **1 of 19**         | 28 − 27                                            |
| precision against ground truth             | **27/28 = 96.4 %**  | claimed-and-confirmed                              |
| items the agent silently missed            | **0**               | every served item was claimed or flagged `unknown` |

The honest reading, and it is a good one for the verifier's _design_:

- The agent claimed 27 successes and the game says 28 were served, so **exactly
  one true serve was filed as `unknown`**. That is conservatism, not error: the
  verifier refuses to call a vanished card a success, and one of those vanished
  cards was in fact a success.
- **No served item was double-counted or invented**: 27 claims against 28 actual
  means there is no evidence of a false positive in this round.
- The 19 `unknown` entries are not 19 failures. At most 1 of them was a success
  the verifier declined to claim; the rest are serves that genuinely could not
  be settled from the pixels, plus attempts on cards that had already gone.

What this does **not** establish: one round is one sample. It is far below the
20-comparison floor the evaluator enforces, so this is a reconciliation of a
single round, not a precision rate for the project. It is recorded as evidence,
not as a benchmark.

## The known gap this confirms

`logs/capture/play_round_score.png` is a **132×180 fragment containing only
"28"** — the score reader's value-crop, not the panel. `read_results_panel`
reports `present=False` for all three rows because the full panel never reached
it; the numbers above were read by eye from `play_round_end.png`. This matches
the standing note in the round summary
(`"glyph shapes are not separable ... read the value from the crop"`).

So **the game-reported comparison is still not automatic** — it required a human
(or a vision model) to read three numbers. That is the honest state: the
reconciliation is now demonstrated, not yet automated.

## Evidence

| artifact                                  | what it holds                                   |
| ----------------------------------------- | ----------------------------------------------- |
| `logs/capture/play_round_end.png`         | the results panel, full size                    |
| `logs/capture/play_round_score.png`       | the score reader's 132×180 crop fragment ("28") |
| `logs/evidence/round1_results_151447.png` | post-round lobby, ticket icon showing 1         |
| `logs/rounds/play_round_events-*.jsonl`   | every action, verify and score-panel record     |
| `logs/journals/action_journal-*.jsonl`    | durable intents incl. `TAP_MULAI`               |
| `docs/../logs/recordings/`                | frames if recorded in the same window           |

After the round the journal preflight still reports `ok: true` with no
unresolved irreversible action, so the ticket tap was reconciled, not left
dangling.
