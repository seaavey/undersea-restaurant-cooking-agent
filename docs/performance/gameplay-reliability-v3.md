# Gameplay reliability v3 — offline hardening status

This report covers the offline work completed in this checkout. No device was
launched, no gameplay round started, no ticket consumed, and no live gesture
dispatched.

## A. Baseline

Historical reports record two rounds with game-reported served items of 40
and 45. The second reported 55 serve gestures, 67 verification checks, 12
rejected first checks (all later recovered), and 55 final internal successes, 25
resting only on card disappearance. Earlier forensics compared 46 accepted
serves to 40 game-reported items. These are historical values, not measurements
from this change. Sources: `docs/performance/post-gameplay-forensics.md` and
`docs/performance/gameplay-reliability-v2.md`.

Current local baseline: `529 passed, 29 skipped, 1 warning` in 91.84 s. Local
real-frame fixtures are missing for some opt-in tests; the ADB integration skip
is also expected while disconnected. The warning is the scrcpy decoder-thread
fixture raising `StreamInterrupted` during a test that tests interruption.

## B. Architecture changes

### Round clock

A warm/drained banner is now an end candidate represented as `UNKNOWN`, not a
terminal `ENDED` state. It is not latched; a later readable bar restores a
measured fraction. Only `round_end_confirmed=True`, supplied by the separate
result overlay path, reports terminal `ENDED/0`. The fraction-derived seconds
remain an estimate based on configured duration; timer-digit OCR remains
unavailable and is not called a direct measurement.

Evidence: synthetic round-clock regression tests. One test was run RED against
the old behavior (`ENDED` instead of candidate) then GREEN after the change.
Historical real-frame examples remain those recorded in the v2 report; the new
rule is not live-validated.

### Serve verification and counters

`ServeOutcome` and `ServeVerification` classify item-count decreases as
`probable_success`, disappearance as `unknown`, and unchanged/missing/low
confidence evidence as `unknown`. `confirmed_success`, `confirmed_failure`, and
`expired` are defined but not inferred from the current card-delta data: there
is no independent score/rejection/expiration signal here. A bounded retry
performs only a fresh observation, never a second gesture. Legacy
`verify_serve()` retains its return type and reports true only for probable
item-count evidence.

Serve verification JSONL events now add `outcome` and `evidence`. Run summaries
add counters for planned, dispatched, probable, confirmed, failed, expired,
unknown, verification checks, and retries. `ExecutionResult.as_dict()` adds the
boolean `dispatched` (true only after the gesture invocation returned); existing
journal stages/schema are unchanged. Weak evidence does not increment successful
serve metrics or the delivered scheduler state.

Dispatched serve actions whose card disappeared are still ambiguous and are
reported as failed for the scheduler's existing bool interface, while metrics
classify them as unknown. No evidence yet supports treating them as expired or
as a successful game-scored serve.

### Recording pipeline

No recording implementation has been added. `ScrcpyStreamCapture` starts scrcpy
writing MKV to a FIFO and a single FFmpeg process reads that FIFO to decode raw
BGR frames. A second FIFO reader would split bytes rather than broadcast them;
an additional scrcpy session is out of scope and duplicates encoding. Review of
the capture topology confirms a single-session tee is feasible: one FIFO reader
must copy identical MKV bytes to the FFmpeg decoder and a bounded video sink.
That topology, its error/backpressure policy, event/frame index, timestamp
mapping, orderly shutdown, and overhead validation remain NOT IMPLEMENTED /
UNVERIFIED. No new video exists.

### Cold-launch recovery

No code change applied. Existing navigator waits up to `launch_timeout` for
known states including `POPUP`, then the normal screen loop closes recognized
promotion overlays. If a known popup appears within the timeout, the existing
loop can close it; when the timeout expires first, launch handling returns
failure before that loop can run. Historical evidence does not timestamp popup
appearance, so the exact trigger is unverified. No change to timeout,
thresholds, or templates is justified without cold-launch frames. Unknown
screens remain fail-closed. No physical launch was attempted.

## C. Evidence labels

- VERIFIED: baseline suite output 529 passed / 29 skipped / 1 warning.
- VERIFIED: a new candidate-only clock regression failed against old behavior
  (expected non-terminal; got `ClockState.ENDED`) and then passed after change.
- VERIFIED: final full suite: 532 passed, 29 skipped, 1 warning in 92.27 s.
- VERIFIED: card disappearance is classified UNKNOWN; no expiration signal is
  inferred from it.
- VERIFIED: no journal record format or capture backend defaults changed.
- UNVERIFIED: cold-launch behavior, recording operation/resource cost, live
  clock/serve behavior, stale-frame cases and all real screen variants.
- NOT REPRODUCIBLE: prior-round serve adjudication; there is no mid-round video.

## D. Tests

Baseline: `.venv/bin/python -m pytest -rs -q` — 529 passed, 29 skipped, 1
warning.

Focused final run:

```
.venv/bin/python -m pytest tests/test_gameplay_pipeline_tahap2b.py \
  tests/test_state_machine_integration.py tests/test_action_verification.py \
  tests/test_round_clock_dynamic.py tests/test_counter_reconcile.py -q
74 passed
```

Final full run: `.venv/bin/python -m pytest -rs -q` — 532 passed, 29 skipped, 1
warning in 92.27 s. The skips are absent recording/live-device fixtures and
private screenshots. The existing scrcpy interruption test emits a thread
warning while asserting the interruption failure; no test failed.

## E. Recording validation

No video produced. Format, duration, representative decoded frame count,
resource use, timestamp alignment, buffer backlog/drop policy, and
interrupted-file integrity: NOT IMPLEMENTED / UNVERIFIED.

## F. Performance

No performance benchmark for these changes. Historical capture numbers (ADB raw
p95 1001 ms, scrcpy p95 244 ms, 75.6% lower) are from
`docs/performance/real-device-validation.md`, not this work. New CPU/RSS,
latency, throughput, disk volume and journal overhead are UNVERIFIED.

## G. Counter semantics

- `serve_planned`: serve decision passed to executor.
- `serve_dispatched`: the gesture method returned; not proof the game reacted.
- `serve_probable`: target item count decreased on the matching card.
- `serve_confirmed`: reserved for independent game-side proof; current evidence
  path emits none.
- `serve_failed`: reserved for explicit negative game-side proof; unchanged
  cards alone remain unknown.
- `serve_expired`: reserved for explicit expiration evidence; disappearance
  alone cannot identify expiry.
- `serve_unknown`: ambiguous/missing/contradictory evidence and unclassified
  serves.
- `serve_verification_checks` and `serve_verification_retries`: observation
  comparisons, never extra gestures.

Slot identifiers can be reused. These units are not directly interchangeable
with game-reported items, and no count is adjusted to force agreement.

## H. Compatibility

`verify_serve()` preserves `(bool, reason)`. Journal lifecycle records remain
backwards compatible. Event fields, counters, and `ExecutionResult.dispatched`
are additive. `capture.backend` remains unchanged. No new dependencies.

## I. Limitations and unresolved risks

1. The scheduler's legacy boolean API treats probable evidence as success for
   scheduling, even though reports now distinguish it. A separate scheduler
   policy for probable vs confirmed needs explicit design and tests.
2. Expiration and game-side score confirmation are not observable from
   `CardDelta` alone.
3. No video or cold-launch implementation landed; task scope is incomplete.
4. `serve_dispatched` is populated only when the executor reports that field;
   fake/legacy executors default false.
5. Bar-derived remaining seconds are estimates and timer digits are not OCR.
6. No live validation was performed.

## J. Next authorized live test

One separately authorized session should record the full round and monotonic
event/action timestamps, confirm no ENDED before the explicit result overlay,
observe cooking beyond the previous false-end time, compare each serve gesture
to item-count changes/card disappearance/explicit expiration, reconcile agent
outcomes against the game tally, confirm no unresolved journal actions, and
measure CPU, RSS, frame throughput, queue backlog/drops, disk bytes and
capture-to-decision p50/p95. That round was not attempted here.

## K. Git status

No commit or push. Modified/new paths include `core/round_clock.py`,
`core/state_machine.py`, `core/action_verification.py`,
`core/action_executor.py`, `tests/test_round_clock_dynamic.py`,
`tests/test_action_verification.py`, `tests/test_counter_reconcile.py`,
`tests/test_state_machine_integration.py`,
`tests/test_gameplay_pipeline_tahap2b.py`, and this report. No logs, videos,
secrets, or device state were written by this work.


## L. Post-merge offline hardening

Journal entries distinguish intent, returned gestures, visual evidence, and
semantic outcomes by action ID. An intent without a terminal ticket verdict
blocks future live input from the same log directory. Historical serve entries
with a visual verdict are read as visual evidence. Explicit operator
reconciliation requires a fresh observation. Damaged records halt live input
until the journal is reviewed.

Each attempted serve verification has one `serve_verify` event. A recapture
after an initial check is one retry. An observation error counts as an
attempt and yields an unknown result. Returned gestures, probable semantics,
and game-reported results remain distinct. The bool `ok` used by scheduling
continues to accept probable evidence after the semantic check.

These changes target offline regression coverage. Historical scores and
performance figures belong to the recorded revisions. New device validation
and journal overhead measurements are pending.
