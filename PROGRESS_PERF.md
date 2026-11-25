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
