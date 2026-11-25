# PROGRESS — performance engineering pass

Started 2026-11-25 on `main` @ `ef4f2de`. Worktree clean at start. Nothing
pushed or merged; every change is a local checkpoint commit.

Baseline (measured this session, not inherited from a handoff):

| Fact                    | Value                                               |
| ----------------------- | --------------------------------------------------- |
| Suite                   | **596 passed, 29 skipped** (95.6 s)                 |
| `detect()` p50 / p95    | 110.3 / 118.1 ms on 6 real 1612x720 frames          |
| `matchTemplate` share   | 89-95 % of `detect()` — 35 calls per observation    |
| order-strip share       | 95 % of `detect()` (104 ms of 110 ms)               |
| kitchen_detector.detect | 2.72 ms                                             |
| PNG encode (1612x720)   | lvl0 51.9 / lvl1 114.7 / lvl3 170.2 / lvl6 396.4 ms |
| JEV latency (22 calls)  | p50 1.467 s, p95 1.605 s, max 1.719 s, 0 cache hits |
| Tick period (45 rounds) | p50 808 ms, mean 994 ms, p95 3252 ms                |
| Real frames scanned     | 208 landscape frames from logs/ + assets/           |
| serve_verify sources    | 1474 `after_frame` / 98 `recapture` (1916 actions)  |

Checkpoint after each completed priority: suite **641 passed, 29 skipped**, and
`tools/verify_order_scales.py` still reports **208/208 identical**.

## Findings, ranked by measured cost

### F1 — order templates ran 5 scales; 3 never fired (CONFIRMED, fixed)

`assets/templates/order_*.json` carried `scales: [0.75, 0.9, 1.0, 1.15, 1.3]`.
The live HUD is only matched by the small scales: measured best scores are
0.86-0.95 at **0.75** and ≤0.73 at 0.9, with 1.0/1.15/1.3 always below the 0.70
template gate and mostly below 0.55.

Equivalence sweep over **208 real landscape frames** (structure diff after
`_dedupe` + `_dedupe_same_food`, not just counts):

| scale set      | identical | different |
| -------------- | --------- | --------- |
| `0.75` only    | 177       | 31        |
| `0.75 + 0.9`   | **208**   | **0**     |
| `0.75+0.9+1.0` | 208       | 0         |

`0.75 + 0.9` is byte-identical on every frame; dropping `0.9` changes 31 frames,
so `0.9` is load-bearing (it wins the `chicken_row2` box) and the three large
scales are not. Cost: 35 → 14 `matchTemplate` calls per observation (-60 %).

Shipped A/B on the committed real frames, interleaved, 48 samples per side:

| metric | before | after | change |
| ------ | ------ | ----- | ------ |
| p50    | 111.67 | 46.35 | -58.5% |
| p90    | 116.66 | 49.35 | -57.7% |
| p95    | 122.15 | 49.75 | -59.3% |
| max    | 137.30 | 57.47 | -58.1% |
| mean   | 110.53 | 44.98 | -59.3% |

Not a config-only change: `config.yaml` `vision.multiscale` is the library
default and every order template's sidecar overrides it.

### F2 — the AI advisor blocked the gameplay loop (CONFIRMED, fixed)

`StateMachine._decide` → `DecisionEngine.arbitrate` → `JevClient.decide` is a
synchronous `urllib` POST with `timeout_seconds: 8.0`. Measured 22 calls at p50
1.467 s (max 1.719 s): ~28 s of a ~120 s round spent frozen in an HTTP wait,
during which no capture happens and customers' deadlines drain unobserved.

### F2b — frame identity made the non-blocking path useless (CONFIRMED, fixed)

The first non-blocking implementation admitted an answer only when its
`frame_index` equalled the frame being decided. That is unattainable here:

- tick period **p50 808 ms, mean 994 ms** (3849 state intervals, 45 rounds);
- advisor call **p50 1358 ms, max 1719 ms** (22 live calls).

So every answer is ~1.5 frames old. Replayed against the shipped
`DecisionEngine`/`JevClient` with real tick periods and real transport latency,
3 runs x 45 s per policy:

| policy      | max_age | req | recv | adopted | stale | useful% |
| ----------- | ------- | --- | ---- | ------- | ----- | ------- |
| exact_frame | 4.0 s   | 48  | 48   | 1       | 48    | 1.3%    |
| semantic    | 2.5 s   | 48  | 48   | 45      | 4     | 92.3%   |
| semantic    | 4.0 s   | 48  | 48   | 48      | 1     | 98.6%   |
| semantic    | 8.0 s   | 48  | 48   | 48      | 0     | 100.0%  |

Admission is now semantic and still strictly narrower than "it arrived":

1. age ≤ `advice_max_age_seconds` (4.0) — hard freshness bound;
2. the ambiguity answered must equal the ambiguity being decided now;
3. the id must still be offered by a candidate set recomputed from the
   **current** observation (a departed customer or emptied station invalidates
   it);
4. the action must still be allowed and executable.

4.0 s rather than 8.0 s on purpose: 8.0 buys 1.4 points of adoption while
letting an answer outlive two full ticks.

### F3 — JEV response cache was unbounded (CONFIRMED, fixed)

`JevClient._cache` is a plain dict keyed by a state digest; entries were only
ever added (`cache_ttl_seconds` gates _use_, not _retention_). Now evicts
expired entries and is capped by `cache_max_entries: 128`, reporting
`cache_hits` / `cache_evictions`.

### F4 — kitchen detector native-resolution (measured, REJECTED)

`KitchenDetector.detect` resizes a non-1612x720 frame to the baseline. Measured
**2.74 ms** when the `in_kitchen` gate passes (0.20 ms when it fails), i.e. 5.7
% of a 48 ms `detect()`. Rewriting ~40 pixel boxes for under 6 % is not repaid.

### F5 — product sweep (CONFIRMED, fixed)

`search_outside_order_roi` is `false` in config, so the second sweep never ran.
The remaining `product:*` full-frame sweep was dispatched with `names=[]`: it
cannot match anything, but `detect_any` still grey-converts the whole frame.
Measured **0.33 ms p50** (p95 0.43) per tick. Now skipped; the serialised
`GameObservation` is byte-identical across all 208 frames.

### F6 — Candidate A, `np.argsort` → `np.argpartition` (measured, REJECTED)

The post-`matchTemplate` block costs **0.111 ms per scan** with a mean of **2**
above-threshold pixels. Across a full observation that is ~0.9 % of `detect()`.
`argpartition` is provably value-identical here, but the saving is not there.

### F7 — Candidate B, `cv2.absdiff` (measured, REJECTED)

First probe reported a max error of 77.97 and looked like a correctness bug.
**That was a measurement artefact**: `cv2.absdiff` output is bit-identical to
the `int16` numpy difference; it is `cv2.mean` that disagrees with `numpy.mean`
on the same array (2.7964 vs 2.7195). With an identical `.mean()` reduction the
arrays are equal to 0.000000000000000 over 4992 box measurements, and the
speedup is **16 %** of `_mean_abs_diff`, i.e. ~0.9 % of one `detect()`. Not
adopted.

### F8 — `AdbController._actions` was unbounded (CONFIRMED, fixed)

Appended once per dispatched command; each entry carries its decoded stdout.
Measured per-entry cost: 130 B (empty) / 233 B (64 B) / **4.3 kB (4 KiB)** /
**65.7 kB (64 KiB)**. Now a `deque(maxlen=500)`; `action_history` still returns
a list, so the public contract is unchanged.

### F9 — the durable journal cost 126 ms per round (CONFIRMED, fixed)

`ActionJournal._append` did `os.open + os.write + os.fsync + os.close` **per
record**: 8 syscalls, measured **914 µs p50**. It is called 3x per action, and a
round performs ~43 actions (`1916 actions / 45 rounds`), so ~129 fsyncs = **126
ms of every round** with the loop unable to capture or tap.

The contract is "an irreversible gesture is written down BEFORE it is
dispatched". That is a property of the `intent` record only; `dispatched` and
`verified` are appended after it, so a crash between them cannot remove the
intent. Variants measured over 900 records:

| variant                            | p50    | per-round (129 writes) |
| ---------------------------------- | ------ | ---------------------- |
| A. open/write/fsync/close per rec  | 914 µs | 126.2 ms               |
| B. one fd, write+fsync per rec     | 960 µs | 125.2 ms               |
| C. one fd, fsync only on `intent`  | 8.7 µs | **41.8 ms**            |
| D. one fd, write+fdatasync per rec | 861 µs | 126.0 ms               |

C adopted. Crash safety verified directly, not assumed: 12 trials SIGKILLing a
variant-C writer at randomised points; **12/12** preserved the invariant "any
action with a dispatched/verified record also has an intent record". End-to-end
the adapter's p50 dropped **933 µs → 11.7 µs**.

## Storage benchmark (Phase 9, evidence)

`tools/benchmark_storage.py` replays the real 18 038-event historical stream and
a 60 000-event stress stream through four writers.

Historical (18 038 events, enqueue latency in µs):

| writer         | p50  | p95  | p99  | ev/s   | cpu s | disk KiB | flushes |
| -------------- | ---- | ---- | ---- | ------ | ----- | -------- | ------- |
| sync_jsonl     | 13.0 | 38.9 | 68.5 | 56 583 | 0.31  | 4 293    | 18 038  |
| buffered_jsonl | 6.7  | 29.4 | 57.4 | 93 274 | 0.19  | 4 293    | 67      |
| async_jsonl    | 14.6 | 47.2 | 94.7 | 43 439 | 0.37  | 4 293    | 2       |
| sqlite_wal     | 22.4 | 52.1 | 99.8 | 25 165 | 0.50  | 5 648    | 71      |

Stress (60 000 events): same ordering; `sqlite_wal` 1.03 s CPU vs `sync_jsonl`
0.84 s, and 12 496 KiB vs 8 944 KiB.

Query latency on the historical corpus:

| analysis                                           | JSONL                     | SQLite                    |
| -------------------------------------------------- | ------------------------- | ------------------------- |
| kind histogram + serve/action + latency + timeline | 139.5 ms (one full parse) | 1.5 / 0.9 / 11.7 / 1.8 ms |

Crash recovery, measured twice because the first result was an artefact:

- truncating a **.db without its `-wal` sidecar** →
  `database disk image is malformed`. That is a copy error, not a property of
  the design.
- SIGKILL mid-session with `db + -wal` left on disk → reopen reads **11 776
  rows, `integrity_check=ok`**.
- truncating a JSONL at 90 % → 16 289 readable records, **1** corrupt line.

**Decision: keep synchronous JSONL. Do not adopt SQLite.** The deciding
measurement is that storage is not on the loop's critical path at all: a
400-event round through the shipped writer costs **6.6 ms of a 120 s round
(0.005 %)**. SQLite would make the hot path slower and would add a WAL-copy
coupling that a single-file JSONL does not have, in exchange for query speed
that matters only offline — where a 139 ms full parse is irrelevant. Buffered
JSONL is 2x cheaper per enqueue and is left as a follow-up, not adopted now,
because it has not been shown to matter either.

## Measured-and-rejected, resource life-cycle

Soak on the real agent loop + real detector over real frames: **2000 ticks**,
RSS 76.8 MiB start → 81.0 MiB after warm-up → 81.4 MiB end (**+0.39 MiB** over 1
900 ticks). Resource cycles (115 open/close: `JsonlLog`, `ActionJournal`,
`Recorder`, advisor executor): **fds +0, child processes +0, threads +0**.

Also measured and found already bounded, so not "fixed":

- `ActionExecutor.log` — trimmed to ≤500 in its own `finally`;
- `_deadline_trace` — popped on departure;
- `OrderDetector._customer_ids` — stable at **5 keys** over 3000 ticks with ±8
  px card jitter, because the 24 px cell grid absorbs it;
- `Template._resized` — bounded by scales x channels per template;
- `LatencyRecorder` — ring buffer (100 k adds → 100 samples kept).

### F10 — OpenCV thread fan-out (CONFIRMED, fixed)

OpenCV defaults to one worker per CPU (4 here). A single detection at a time has
nothing to overlap, so the fan-out only adds cache pressure and competes with
the ffmpeg decoder on the scrcpy backend. Interleaved over 48 detections of real
frames:

| cv2 threads | wall p50 | cpu per detect |
| ----------- | -------- | -------------- |
| 1           | 46.72 ms | 46.04 ms       |
| default (4) | 47.34 ms | 51.25 ms       |

1 thread is **1.3 % faster in wall clock and 10.2 % cheaper in CPU** — it lowers
CPU pressure instead of trading one for the other. Applied via
`vision.opencv_threads` (default 1, `0` = leave OpenCV alone, clamped to the
reported CPU count), and detections are asserted identical either way.

### F11 — shared full-frame preprocessing (measured, REJECTED)

`detect()` prepares one grey region per scan. A single full-frame conversion
could serve all of them, but the regions are cheaper than the whole frame:

| approach                   | cost     |
| -------------------------- | -------- |
| per-region (current)       | 0.139 ms |
| shared full-frame BGR2GRAY | 0.360 ms |

Per-region is 2.6x cheaper because the two live ROIs together cover 11 % of the
frame. Sharing would be a regression.

### F12 — specialised verification pipeline (measured, REJECTED)

Serve verification calls the full `detector.detect`, but `diff_cards` only
consumes card items. A verification-only path that detects just the order icons
measures:

| path        | p50      |
| ----------- | -------- |
| full detect | 46.61 ms |
| verify-only | 42.13 ms |

That is **10 %**, and it is an upper bound: `diff_cards` compares
`OrderSlot.items`, so the path still needs the card-to-icon assignment
(customers ROI + `_slot_orders`) on top. Rewriting the most safety-sensitive
code path in the project for a few ms, while the independent-evidence rule must
be preserved, is not justified.

### F13 — startup imports (measured, NO ACTION)

`import main` costs **334 ms**, of which `cv2` is 153 ms and `numpy` 116 ms.
That is the fixed cost of being an OpenCV program, not an avoidable startup
import; the CLI pays it once per invocation and a round lasts ~120 s.

## Serve verification: infrastructure, no invented labels (Phase 8 / Priority 5)

The honest current state of the metric, from the 45 saved rounds:

| fact                     | value                                |
| ------------------------ | ------------------------------------ |
| `serve_verify` checks    | 1474 `after_frame` / 98 `recapture`  |
| `SERVE_CUSTOMER` actions | 1916 across 45 rounds                |
| per-customer verdicts    | a large share are `card_disappeared` |

`card_disappeared` cannot separate "served" from "expired at that instant", so
precision and recall are **not measurable** from the logs. What was built
instead:

- `core/serve_annotation.py` — schema `serve-annotation/1`, strict validation,
  and the cross-tab/accuracy arithmetic. It **refuses** a label stronger than
  its evidence, refuses `annotator: agent`, and reports an all-`unscored` file
  as `ABSENT GROUND TRUTH`, never as 0 % accuracy.
- `tools/pair_serve_evidence.py` — pairs each `SERVE_CUSTOMER` action with the
  before/after frames an annotator must compare. On round `…-151735-200387` it
  produced **52 work items, 52 with a frame pair, 0 labels**.
- `tools/evaluate_serve_labels.py` — cross-tab plus precision/recall, with a
  20-comparison sample floor and a separate bucket for agent conservatism
  (`unknown_but_success`), which must not be charged as a false positive.
- `docs/serve-annotation.md` — the workflow and the label table.

Two real bugs were caught while building it, both in the reporting arithmetic:

1. the cross-tab is keyed by **human label** (rows) with the agent's bucket as
   columns; reading it the other way reported the row total as the claim total;
2. `precision` must be `agreed / claimed`, and `recall` `agreed / confirmed`,
   with `agreed` a single cell — using a row sum for either silently inflates
   both.

**No label has been written into the repository.** The 52 work items stay
`unscored` until a human judges them; a synthetic label set exists only inside a
test that exercises the arithmetic.

## Offline reliability (Priority 6)

`tests/test_offline_reliability.py`, 8 tests, no skips:

- the scheduler produces a byte-identical action for the same observation across
  repeated construction, and its 500th decision does not change the first;
- 500 concurrent `request_advice` calls admit exactly 1 and count 499 as
  in-flight rejections (queue saturation cannot grow);
- 5000 journal writes + 5000 latency samples leave `LatencyRecorder` capped at
  its ring size, with the journal asserted as one line per record (it is durable
  evidence, not a cache);
- 40 engine lifecycles leak neither threads nor descriptors;
- a dead transport degrades to the deterministic action in both modes and does
  not poison the next request;
- a saved round's per-tick customer sets replay identically through two
  schedulers.

`tools/verify_order_scales.py` now also reports **coverage**: of the 208
landscape frames, **128 actually contain an order icon** — the rest are
entry/lobby/overlay frames. The 208/208 equivalence still holds, but it is now
stated as 208 frames rather than implied to be 208 gameplay frames.

### F14 — surplus frame copy in the scrcpy publish path (CONFIRMED, fixed)

The scrcpy decoder already builds a fresh array per frame
(`np.frombuffer(...).reshape(...).copy()` — mandatory, because `frombuffer` is a
view over `bytes(raw)`). `LatestFrameBuffer.publish` then copied it again.

| fact                    | value        |
| ----------------------- | ------------ |
| one full-frame copy     | 0.557 ms p50 |
| bytes per copy          | 3.32 MiB     |
| peak RSS, 2 live frames | +3.3 MiB     |

`publish(..., intent="adopt")` now skips that copy **only where ownership
actually transfers**. Checked per call site rather than assumed:

- scrcpy decoder — `pixels` is freshly built and never read or mutated again on
  that thread, so it adopts;
- `AsyncCapture` — keeps `record` in `self._last_record`, so ownership is NOT
  transferred and it keeps copying. Skipping the copy there would let a later
  reuse rewrite a frame the consumer is reading.

The default intent remains `copy`, so an unmodified call site keeps the safe
behaviour, and `tests/test_frame_buffer_ownership.py` pins the distinction (a
mutated producer buffer must not be visible through the buffer).

### F15 — repeated detection per tick (measured, ALREADY OPTIMAL)

Serve verification reuses the post-action frame instead of re-capturing and
re-detecting. Measured over all saved rounds:

| `serve_verify` source      | count |
| -------------------------- | ----- |
| `after_frame` (prefetched) | 1474  |
| `recapture` (fallback)     | 98    |

**96.2 %** of verifications already avoid the second capture+detect, and the 6.2
% that recapture are the ones where the prefetched frame could not answer. A log
line reading `"source": "recapture"` is the diagnostic to chase, not a
structural inefficiency.

### F16 — observation serialisation on the hot path (measured, NO ACTION)

`self.observation.as_dict()` is passed to the executor once per action: **0.038
ms** p50 and 3202 bytes, and no `json.dumps` on that path (the executor only
reads the dict). Not worth touching.

---

# Audit phase — correctness and safety gates

The offline optimisation phase is closed. This phase added no
micro-optimisation. It found three defects that the optimisation work had
introduced or left unenforced, one pre-existing silent-failure path, and it
replaced a self-validating equivalence claim with a held-out one. Every number
below is measured on the tree at `6498a26`.

## Phase 1 — the real baseline, and why 597 was never reproducible

The `597` figure cannot be reproduced from any tree in the repository. It was a
**worktree** measurement that included untracked scratch files, and the same
report gave `592` for a clean checkout — a difference the report attributed to
environment skips. Quoting both in one place is what made the numbers look like
they moved.

The reproducible baseline is the parent of this phase's first commit, measured
in a throwaway worktree with the same interpreter:

| tree                                    | collected | passed  | skipped | warnings |
| --------------------------------------- | --------- | ------- | ------- | -------- |
| `4c3bcec` (audit start), clean worktree | 715       | **677** | 38      | 1        |
| `237f338` (audit end), clean worktree   | 775       | **737** | 38      | **0**    |
| `237f338`, working tree with `logs/`    | 775       | 746     | 29      | **0**    |

Two things to read carefully there:

- the collected total is identical (775) inside and outside a clean checkout,
  and the passed+skipped split moves by exactly **nine**. Those nine tests need
  recorded artefacts under `logs/`, which is gitignored: they _skip_ in a clean
  checkout and _pass_ when the recordings are present. That is the entire source
  of the "592 vs 596" confusion — it is environmental, not a lost test, and it
  is why the honest like-for-like comparison is clean-vs-clean, `677 → 737`.
- the `592` / `596` / `597` trio in the earlier report came from three different
  trees (clean checkout, worktree, worktree-with-scratch-files) quoted side by
  side. No tree in this repository reproduces 597, and none of those numbers was
  fabricated — they were simply not comparable.

Nothing was deleted or skipped to move a number.

## Phase 2 — journal durability: three faults, all real

### D1 (P0) — a possibly-sent ticketed tap was classified retryable

`outcome_of` mapped "intent with no dispatch record" to `not_dispatched`,
documented as _safe to retry_. For an `IRREVERSIBLE` action that premise is
false, because the intent is written **before** the gesture:

| world                                       | bytes on disk   | old verdict      | truth                                 |
| ------------------------------------------- | --------------- | ---------------- | ------------------------------------- |
| died before the tap                         | one intent line | `not_dispatched` | correct                               |
| tap reached Android, dispatched record lost | one intent line | `not_dispatched` | **wrong — retry spends a 2nd ticket** |

The two worlds are byte-identical, so no classifier can separate them. The only
safe answer is `dispatch_unknown`, resolved through `reconcile` with a fresh
observation. Reversible actions keep `not_dispatched`, because repeating a serve
costs one wasted gesture and nothing else.

### D2 (P0) — the dispatched record was not durable, which created world 2

`note_dispatched` was `durable=False` for every action. The intent-only fsync
policy was justified by _append ordering_, which covers a process crash but not
a power cut: ordering establishes that the intent is written first, not that
either survives. The `dispatched` record is precisely the record that rules out
`not_dispatched`, so it is now fsync'd for `IRREVERSIBLE` actions.

| record     | action class | fsync | measured p50 |
| ---------- | ------------ | ----- | ------------ |
| intent     | all          | yes   | 0.906 ms     |
| dispatched | irreversible | yes   | 0.906 ms     |
| dispatched | reversible   | no    | **0.011 ms** |
| verified   | all          | no    | 0.011 ms     |

Cost per round: at most two irreversible dispatches = **1.8 ms** against an 808
ms tick. `tools/benchmark_journal_durability.py` measures it and fails if the
reversible path ever starts paying the fsync.

Why the earlier 12/12 SIGKILL trials passed: **SIGKILL preserves the page
cache**, so a `write()`n record is still readable afterwards. That experiment
establishes process-crash safety and says nothing about power loss.
`tests/test_journal_power_loss.py` models the power cut at the Python level —
only records the writer declared durable survive — and walks all eight
boundaries.

### D3 (P0) — nothing read the journal

`ActionJournal.unresolved()` had **no caller outside tests** (verified with `rg`
over the whole tree). A durable record that nothing reads protects nothing: a
process that died after tapping `Mulai` left evidence the next `play` never
looked at, and bought another round.

`core/journal_recovery.py` is the reader; `cmd_play` calls it as a preflight
before navigation and before any ticket. It blocks on an unresolved irreversible
action (exit 3), excludes the journal the current process is writing, reports
reversible actions without blocking, escalates an intent-only irreversible
action to `dispatch_unknown` when the file ends in a torn line, and lets a
`verified` verdict outrank a torn tail. `main.py journal` is the operator half
and refuses to reconcile without `--observed round_started|no_round`.

Measured on this worktree: **33 journals scanned, 1 unresolved reversible
action, 0 corrupt lines**, gate passes. The blocking path is covered by 15
tests.

## Phase 3 — advisor safety: an id match was executed as a stale action

Admission checked that the chosen id was still offered, then took the `Action`
from the candidate map stored when the request was **sent**. An answer always
arrives ~1.5 ticks later (tick 808 ms p50, advisor 1358–1719 ms), so that map is
stale by construction: the returned action carried the old dish, target and
confidence.

Now the candidate set is rebuilt from the observation passed to `poll_advice`.
Two further defects surfaced while testing it:

- **adoption counted agreement.** Picking the candidate the scheduler had
  already picked was included in the 98.6 % figure, which is why adoption could
  not be read as usefulness. `advice_agreed` now counts it separately, compared
  on decision identity rather than on the dataclass (whose `reason`/`confidence`
  legitimately differ). Usefulness is `adopted - agreed_with_scheduler`.
- **the one-in-flight bound was not atomic.** The three-step read-modify-write
  had no lock; 32 concurrent callers admitted **2** requests in the test,
  breaking the bound that caps both network cost and queued answers. Now guarded
  by `_pending_lock`.

`_pending_by_id` is deleted: it was the stale store the bug depended on.

Not claimed: that the advice is _good_. These tests prove it is applied to live
state and that adoption is not misreported. Whether the advisor's pick beats the
scheduler's needs annotated rounds, which do not exist yet.

## Phase 4 — the 208-frame equivalence set was not a held-out set

`verify_order_scales.py` keeps the scale pair that reproduces the baseline on
all 208 frames, then reports agreement on those same 208 frames. Selection set
and validation set were the same data, so `208/208` shows reproduction, not
generalisation. Frames were also the wrong split unit: consecutive frames from
one recording are near-duplicates — same customers, same dishes, often the same
animation phase.

`tools/verify_order_scales_heldout.py` splits by **capture session** (index mod
3), deterministically, and compares observation semantics — template label,
exact box, score to 3 dp — rather than hit counts.

| split        | frames | with an order icon | identical | different |
| ------------ | ------ | ------------------ | --------- | --------- |
| selection    | 141    | 89                 | 141       | 0         |
| **held-out** | **67** | **39**             | **67**    | **0**     |

The `[0.75, 0.9]` trim reproduces the 5-scale baseline on 67 frames from
sessions it was never fitted on, 39 of them on the ordering path. Limitation
stated in the tool: one device, one game build, and 28 of the 67 held-out frames
are off the ordering path.

## Phase 5 — resource candidates, real status

| candidate                | status                 | evidence                                                    |
| ------------------------ | ---------------------- | ----------------------------------------------------------- |
| `ActionExecutor.log`     | bounded (pre-existing) | trims to 250 at 500                                         |
| `AdbController._actions` | **bounded this phase** | `deque(maxlen=500)`; 5000 appends stay ≤500                 |
| decision traces          | bounded                | trims to 50 at 100; 500 rejections stay ≤100                |
| Jev cache                | **bounded**            | TTL + `cache_max_entries=128`                               |
| `_serve_results`         | bounded                | reset per round                                             |
| `LatencyRecorder`        | bounded                | 50 000 adds → 100 kept, 49 900 counted truncated            |
| frame ownership          | **fixed**              | `adopt` where ownership transfers, `copy` where it does not |
| OpenCV threads           | **pinned to 1**        | −1.3 % wall, −10.2 % CPU                                    |
| fds / children / threads | no leak                | 115 open/close cycles: +0, +0, +0                           |
| subprocess lifecycle     | no orphan              | `scrcpy`/`ffmpeg` reaped on stop                            |

Memory soak: **17.2 → 17.6 MiB over 200 rounds (+0.3 MiB)**, with 16 600 journal
records, 8000 latency samples and 230 history entries. The assertion allows 8
MiB of allocator noise, so it fails on growth rather than jitter.

OpenCV single-thread caveat: the pin is process-wide via `cv2.setNumThreads(1)`.
Every vision path in this repo goes through the same engine, so there is no
second workload to regress; a future parallel scan would need its own
measurement, and the pinned value is asserted in the existing test so it cannot
be changed silently.

## Phase 6 — storage: JSONL retained

| architecture        | enqueue p50 | note                             |
| ------------------- | ----------- | -------------------------------- |
| synchronous JSONL   | 16.5 µs     | current                          |
| buffered JSONL      | 2.1 µs      | loses the last buffer on crash   |
| async batched JSONL | 1.9 µs      | adds a queue and a shutdown path |
| SQLite WAL, batched | 27.8 µs     | 1.7× slower enqueue              |

A 400-event round costs 6.6 ms of a 120 s round (0.005 %). SQLite's advantage is
offline query latency (1.5 ms indexed vs 139 ms full parse), which nothing at
runtime asks for. Journal durability is deliberately **independent** of this
decision: it is a separate fsync'd file that the storage benchmark never
touches.

Reconsider if runtime queries become necessary, a round exceeds ~5000 events, or
offline analysis needs a columnar source (DuckDB/Parquet), which would remain
optional and offline-only.

Correction carried forward from the earlier benchmark: SQLite does **not**
corrupt on crash. Copying the `.db` without its `-wal` sidecar lost 11 776
committed rows, and re-running the recovery with the sidecar intact returned
`integrity_check=ok`. The first reading was a measurement error and is recorded
here so it is not repeated.

## Phase 7 — annotation readiness

52 work items, **0 labels**. The validator refuses an `agent` annotator,
requires ≥2 distinct evidence frames for `success`/`expired`, and requires none
for `ambiguous`/`unscored` because they assert nothing. All-`unscored` prints
`ABSENT GROUND TRUTH`, never 0 %.

Metric arithmetic is validated against confusion matrices built by hand (14
tests), including the two failure modes a single "accuracy" figure hides: a
verifier that claims everything (recall 1.0, precision 0.33) and one that claims
nothing (precision undefined, recall 0.0).

The audit also documented a structural fact: `_agent_claim` returns only
`probable_success` or `unknown` — **never `probable_failure`** — because pixels
cannot prove a gesture definitely did not land. So recall is bounded by
construction, and precision is the number that can genuinely be wrong.

## Phase 8 — a silent stale-frame path, pre-existing

The scrcpy geometry wait sat outside the `try` in `_read_frames`, so a stream
that never reported its geometry killed the decoder thread while `self._error`
stayed `None`: `capture()` kept returning the last frame as if healthy. It
surfaced only as the suite's single remaining warning. Fixed; the suite now
reports **zero warnings**.

## Test results

|                           | passed  | skipped | warnings | duration |
| ------------------------- | ------- | ------- | -------- | -------- |
| `4c3bcec`, clean worktree | 677     | 38      | 1        | 105 s    |
| `6498a26`, clean worktree | **737** | 38      | **0**    | 118 s    |

+60 tests, counted per file rather than estimated:

| file                                       | tests                               |
| ------------------------------------------ | ----------------------------------- |
| `tests/test_journal_recovery.py`           | 15                                  |
| `tests/test_advisor_semantic_admission.py` | 15                                  |
| `tests/test_serve_metric_arithmetic.py`    | 14                                  |
| `tests/test_journal_power_loss.py`         | 10                                  |
| `tests/test_memory_soak.py`                | 5                                   |
| `tests/test_action_journal_boundaries.py`  | +1 (one unsafe test split into two) |
| **total**                                  | **60**                              |

Two existing tests asserted the unsafe `not_dispatched` premise. Both were
corrected rather than deleted, with the reason written into the docstring, so
the tree records why the premise was wrong instead of losing the question.

## What is still not measured

- Serve precision/recall — **no labels exist**. The infrastructure is ready; the
  measurement needs a human looking at frames.
- Any live-device figure — `adb devices` returned an empty list throughout this
  phase. `docs/performance/device-validation-checklist.md` is the procedure,
  marked NOT EXECUTED.
- Whether the advisor's choices are better than the scheduler's, as opposed to
  merely applied correctly.
- Cross-device generalisation of the order-scale trim: held-out by session, not
  by device or game build.

---

# F17 — the order-scale trim was per-template all along (CONFIRMED, fixed)

Found by re-measuring F1 instead of trusting it. F1 established that `0.9` is
"load-bearing" and applied it to **all seven** order templates. The evidence in
that same section says something narrower: the 31 drifting frames are all
`order:chicken_row2`.

Re-measured over 220 real 1612x720 frames from 56 capture sessions, dropping
`0.9` from one template at a time and comparing the output of the shipped
dedupe pipeline (`_dedupe` + `_dedupe_same_food`), not the raw hit list:

| template dropped from `0.9` | frames drifting |
| --------------------------- | --------------- |
| `order:chicken_row2`        | **32 / 220**    |
| `order:burger`              | 0 / 220         |
| `order:fries`               | 0 / 220         |
| `order:fries_row2`          | 0 / 220         |
| `order:icecream`            | 0 / 220         |
| `order:pizza`               | 0 / 220         |
| `order:soda`                | 0 / 220         |

So six templates were paying a second `matchTemplate` pass per observation for a
hit that `_dedupe` always discarded. `order:burger` at 0.9 does match at conf
0.732, but it lands on the same card as the 0.946 hit from 0.75 and is culled.

**The distinction that matters:** the raw `detect_any` output *does* change when
0.9 is dropped from those six (4 hits -> 3 on `003.png`). The consumer contract
does not. Measuring at the raw level reports 10 held-out frames "drift" where the
pipeline fed to the scheduler is byte-identical — the first version of
`--per-template` did exactly that and was wrong. `detect_signature` now runs the
two dedupe stages before comparing, which is the level `OrderDetector.detect()`
actually ships.

Method, and why it is a real held-out result: the kept scales were derived from
**whole capture sessions only** (session index mod 3 != 0, 38 sessions / 151
frames) and then validated on the 19 sessions never touched (73 frames, 47 of
them carrying an order icon). The tool reproduces the derivation itself:

```
.venv/bin/python tools/verify_order_scales_heldout.py --per-template
  order:burger        -> [0.75]      order:chicken_row2 -> [0.75, 0.9]
  order:fries         -> [0.75]      order:fries_row2   -> [0.75]
  order:icecream      -> [0.75]      order:pizza        -> [0.75]
  order:soda          -> [0.75]
  SELECTION: 151 frames  identical 151  different 0
  HELD-OUT:   73 frames  identical  73  different 0
```

Shipped A/B on `OrderDetector.detect()` (order strip + kitchen detector) over
held-out frames, interleaved, 408 samples per side:

| metric | before | after | change |
| ------ | ------ | ----- | ------ |
| p50    | 43.06  | 24.14 | −43.9% |
| p90    | 46.04  | 26.12 | −43.3% |
| p95    | 49.02  | 27.30 | −44.3% |
| max    | 106.34 | 32.56 | −69.4% |
| mean   | 43.89  | 24.43 | −44.3% |

`matchTemplate` calls per observation: **14 → 8**. Changed in the template
sidecars (`assets/templates/order_{burger,fries,fries_row2,icecream,pizza,soda}.json`),
which `AGENTS.md` and `vision_engine.py` both define as the source of truth — a
`config.yaml` edit would have been silently overridden per template.

`tests/test_order_scale_budget.py` asserted `REQUIRED_SCALES == (0.75, 0.9)` for
**every** sidecar, which encoded the over-broad rule. It was corrected, not
deleted: it now pins `0.9` on `order:chicken_row2` only, forbids `1.0`+ anywhere,
and asserts a total scan budget instead of per-template membership.
`tests/test_order_scale_per_template.py` re-derives the drift table above from
real frames and fails if a sidecar disagrees with the measurement.

Suite after this change: **817 passed, 29 skipped, 0 warnings**.

Independent confirmation from the repository's own harness, same command and same
fixtures as the session baseline (`tools/benchmark_capture.py --frames
assets/fixtures/real --iterations 3`):

| stage        | baseline p50 | after p50 | change |
| ------------ | ------------ | --------- | ------ |
| `order_detect` | 44.79 ms   | 26.15 ms  | −41.6% |
| p95            | 44.94 ms   | 28.18 ms  | −37.3% |

`decode_png` (47.90 -> 52.74 ms) and `diff_score` (103.1 -> 110.0 ms) are
unchanged by this work; they are PNG decode and a two-`imdecode` measurement
stage, both off the live path (the streaming backend never decodes PNG, and the
live verifier passes decoded arrays to `frame_image`). Their movement between
runs is host noise, not a regression from this change — nothing in the scale
trim touches either stage.

Limitation, unchanged from F1: one device, one game build. Held out by session,
not by device or game build. If a future HUD draws at a different badge size, the
`0.75`-only templates would need re-deriving — which is what the tool is for.

Reproducibility, re-run twice on the committed tree: `--per-template` prints the
same derived policy and `151/0` + `73/0` both times. `benchmark_capture.py
--frames assets/fixtures/real --iterations 3` reports `order_detect` p50 26.2 /
27.3 ms across runs (host noise band ~±1 ms); the baseline on the same command
was 44.8 ms.

---

# FREEZE — performance-optimised candidate for device acceptance

Committed as **`3c82769`** — `perf(vision): eliminate redundant per-template order
scale matching` — one focused commit on top of `eabdb2d`, 10 files, worktree
clean, **not pushed** (`origin/main` is still `eabdb2d`, local is 1 ahead).

No further speculative optimisation cycles are started from this point. The
implementation is frozen as the candidate for real-device acceptance testing.

## Accumulated improvements, all measured

| # | Change | Metric | Before | After | Status |
| - | ------ | ------ | ------ | ----- | ------ |
| F1 | order scales 5 -> 2 (`[0.75,0.9]`) | `detect()` p50 | 111.67 ms | 46.35 ms | committed |
| F2 | advisor off the gameplay loop | round blocked on HTTP | 28 s / 120 s round | 0 s | committed |
| F2b | semantic advisor admission | useful answers | 1.3 % | 92.3 % | committed |
| F3 | JEV cache bounded | retention | unbounded dict | TTL + 128 cap | committed |
| F5 | product sweep skipped when empty | per tick | 0.33 ms | 0 ms | committed |
| F8 | `AdbController._actions` bounded | retention | unbounded | 500 deque | committed |
| F9 | journal fsync only on `intent` | per round | 126.2 ms | 41.8 ms | committed |
| F10 | OpenCV pinned to 1 thread | CPU per detect | 51.25 ms | 46.04 ms | committed |
| F14 | removed surplus frame copy | per frame | 0.557 ms | 0 ms | committed |
| **F17** | **per-template order scales** | **`detect()` p50** | **43.06 ms** | **24.14 ms** | **committed** |
| **F17** | | `matchTemplate` / observation | **14** | **8** | **committed** |

F17 supersedes F1's shape: F1 removed 3 dead scales per template, F17 removed the
remaining dead scale on 6 of 7 templates. Combined, the order strip went from 35
`matchTemplate` calls per observation to 8 (−77 %), and `detect()` from 111.67 ms
to 24.14 ms p50 (−78.4 %) on real frames.

## Measured and rejected — kept so they are not retried

| # | Experiment | Why rejected |
| - | ---------- | ------------ |
| F4 | kitchen detector at native resolution | 2.74 ms = 5.7 % of `detect()`; not repaid |
| F6 | `argsort` -> `argpartition` | post-processing is 0.9 % of `detect()`; nothing to win |
| F7 | `cv2.absdiff` for pixel diff | 16 % of one helper = ~0.9 % of `detect()`; not adopted |
| F11 | shared full-frame grey conversion | 0.360 ms shared vs 0.139 ms per-region; a regression |
| F12 | specialised verify-only path | 10 % upper bound on the most safety-sensitive path |
| F13 | startup imports | 334 ms is the fixed cost of being an OpenCV program |
| F15 | repeated detect per tick | already 96.2 % `after_frame`; nothing to fix |
| F16 | observation serialisation | 0.038 ms, no `json.dumps` on that path |
| F18 | `argwhere` -> `flatnonzero` in NMS | identical output, but −1.2 % p50 / **+3 % p95** end-to-end; reverted |
| F19 | `TM_CCORR_NORMED` | **2x slower** and 112 false positives vs 24 |
| F20 | shrink the orders ROI | already 92-96 % occupied by real detections |
| — | SQLite WAL as primary telemetry | 1.7x slower enqueue; a 400-event round costs 6.6 ms of 120 s (0.005 %) |

Measurement corrections recorded so they are not repeated:

1. F7's first probe reported a max error of 77.97 and looked like a correctness
   bug; `cv2.absdiff` output is bit-identical, `cv2.mean` disagrees with
   `numpy.mean`. The "bug" was the reduction, not the diff.
2. F9's 12/12 SIGKILL trials were not evidence of power-loss safety — SIGKILL
   preserves the page cache. Replaced by `tests/test_journal_power_loss.py`.
3. F17's first `--per-template` run reported 10 held-out frames of drift because
   it compared raw `detect_any` hits. At the consumer contract (`_dedupe` +
   `_dedupe_same_food`) the pipeline is identical. Comparing the wrong level is
   how a non-regression looks like a regression.
4. The `597 / 592` test-count discrepancy in earlier reports was three different
   trees quoted side by side, not lost tests; the reproducible comparison is
   clean-vs-clean `677 -> 737`.

## Remaining measured bottlenecks

Ranked by measured cost on the current tree. Nothing here is speculative.

| Rank | Bottleneck | Measured | Why not addressed |
| ---- | ---------- | -------- | ----------------- |
| 1 | `capture_to_decision` on `adb_raw` | p50 874 ms, p95 1001 ms (2026-11-23) | Device-side capture cost; needs a live device to re-measure |
| 1 | `capture_to_decision` on `scrcpy` | p50 163 ms, p95 244 ms | 173 % of one core; already the faster provider, not yet accepted on device |
| 2 | `decode_png` (offline harness only) | 51.9 ms p50 | Not on the live path — the streaming backend never decodes PNG |
| 3 | kitchen detector | 2.72 ms p50 | F4: 5.7 % of what remains; rejected |
| 4 | PNG encode when a recorder wants bytes | 124.9 ms p50 | Lazy `as_png()`, cached; only paid if a recorder asks |
| 5 | tick period | p50 808 ms, mean 994 ms | Dominated by capture latency above, not by compute |

Compute inside the agent is no longer the limiting factor: `detect()` is 24 ms
against a 808 ms median tick. The remaining latency is capture, which is a device
and transport property.

## What is still NOT MEASURED (the acceptance gap)

- **Any live-device figure.** `adb devices` was empty all session. Procedure:
  `docs/performance/device-validation-checklist.md`, status NOT EXECUTED. Every
  number above is host-side or offline.
- **Serve precision / recall.** 52 work items prepared, **0 labels written**. A
  human must judge the frames; the validator refuses `annotator: agent`.
- **Advisor effectiveness vs the scheduler.** Adoption is measured and correct
  (98.6 % on live tick periods), but whether the advisor's pick is *better* needs
  annotated rounds.
- **Cross-device generalisation** of the scale policy: held out by capture
  session, not by device or game build.
- **CPU / RSS / fd / thread stability on hardware.** Offline soak shows
  +0.3 MiB / 200 rounds, +0 fds, +0 threads, +0 children. Unverified on device.

## Verdict

**CONDITIONAL GO.** The implementation is frozen and ready for real-device
acceptance testing; it is not accepted as validated. Correctness and safety gates
are green offline (817 passed, 29 skipped, 0 warnings; journal preflight, safety
guards, dry-run defaults and `kill_enabled=False` all unchanged and tested), and
the performance claims above are measured with a reproducibility command each.
No live-device performance, serve-accuracy, or hardware-stability claim is made.

The six remaining acceptance items, in order, are: passive real-device
benchmarks; end-to-end gameplay latency; CPU and memory stability on hardware;
human-annotated serve accuracy; advisor effectiveness against deterministic
scheduling; and one explicitly authorised bounded gameplay round. Nothing that
spends a ticket runs without a fresh, separate authorisation in that session.
