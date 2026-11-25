# PROGRESS — performance engineering pass

Started 2026-11-25 on `main` @ `ef4f2de`. Worktree clean at start.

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
| Real frames scanned     | 208 landscape frames from logs/ + assets/           |
| serve_verify sources    | 1474 `after_frame` / 98 `recapture` (1916 actions)  |

## Findings, ranked by measured cost

### F1 — order templates run 5 scales; 3 of them never fire (CONFIRMED, fixed)

`assets/templates/order_*.json` carry `scales: [0.75, 0.9, 1.0, 1.15, 1.3]`. The
live HUD is only matched by the small scales: measured best scores are 0.86-0.95
at **0.75** and ≤0.73 at 0.9, with 1.0/1.15/1.3 always below the 0.70 template
gate and mostly below 0.55.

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

Not a config-only change: `config.yaml` `vision.multiscale` is the library
default and every order template's sidecar overrides it.

### F2 — the AI advisor blocks the gameplay loop (CONFIRMED, fixed)

`StateMachine._decide` → `DecisionEngine.arbitrate` → `JevClient.decide` is a
synchronous `urllib` POST with `timeout_seconds: 8.0`. Measured 22 calls at p50
1.467 s (max 1.719 s): ~28 s of a ~120 s round spent frozen in an HTTP wait,
during which no capture happens and customers' deadlines drain unobserved.

### F3 — JEV response cache is unbounded and never evicted (CONFIRMED, fixed)

`JevClient._cache` is a plain dict keyed by a state digest; entries are only
ever added (`cache_ttl_seconds` gates _use_, not _retention_). A long session
accumulates one `JevResponse` (including the raw model text) per distinct state.

### F4 — kitchen detector native-resolution (measured, NOT changed)

`KitchenDetector.detect` resizes a non-1612x720 frame to the baseline. Measured
2.72 ms for a full frame, so the resize cannot repay a rewrite of ~40 pixel
boxes. Recorded as measured-and-rejected.

### F5 — product detection double-scan (measured, NOT changed)

`search_outside_order_roi` is `false` in config, so the second sweep never runs.
The remaining `product:*` full-frame scan is a no-op: the library contains zero
`product:*` templates (`_names_with_prefix("product:")` → `[]`).
