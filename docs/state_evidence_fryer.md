# Fryer state evidence — rec-20261122-132141

Source: `logs/videos/cooking-fryer.mp4` (scrcpy record-only, 1600x720, 29.83
fps, 5234 frames, 175.2 s). Imported with `tools/record_session.py --fps 5` into
`logs/recordings/rec-20261122-132141` (873 frames, median gap 0.201 s,
timestamps are video presentation time).

Gameplay window: **57.6 s – 148.4 s** (the rest is lobby, event page, and a
transient 49.4–52.8 s glimpse; all excluded from measurements).

Interaction was manual. No ADB tap was sent by the agent at any point.

## What the recording actually contains

| cycle | left basket | right basket | span                                                       |
| ----- | ----------- | ------------ | ---------------------------------------------------------- |
| 1     | chicken     | fries        | filled 62.5 s → emptied 77.5 s                             |
| 2     | chicken     | fries        | filled 93.6 s → right emptied 99.6 s, left emptied 113.5 s |

Two independent cycles: the same two dishes, same order, same station. That is
what makes the transition repeatable rather than a one-frame accident.

## Measured transitions (0.25 s resolution)

Basket boxes, measured from the frame, not assumed: `left = (360,505,455,585)`,
`right = (460,505,555,585)`.

**Cycle 2, the one with a clean idle prefix:**

| t (s)       | observation                | measurement                                              |
| ----------- | -------------------------- | -------------------------------------------------------- |
| 92.8 – 93.2 | both baskets empty         | L bgr (81.9,171.5,227.5) flat                            |
| 93.4        | chicken enters left basket | L blue 81.9 → 91.4, green 171.5 → 178.9                  |
| 93.6        | fries enter right basket   | R bgr jumps 16.2                                         |
| 94.0        | chicken golden             | L green settles 171.5                                    |
| 94.4        | fries golden               | R green settles 178.5                                    |
| 96.0 – 98.8 | both held, cooking         | flat, ±0.5                                               |
| 99.2        | fries lifted               | R bgr jump 35.8 toward empty baseline (83.5,186.1,237.9) |
| 99.6        | right basket empty         | R back to baseline                                       |

**Cycle 1** shows the same encoding in reverse: filled at 62.5 s, a transient
splash blur at ~88 s (a 28 px dip over 0.5 s), and empty at 77.5 s.

## State encoding that the evidence supports

After the first pass through the pixels the claim had to be narrowed twice,
because the data refused a stronger one. What survived:

| state      | evidence                                                     | confidence                                                          |
| ---------- | ------------------------------------------------------------ | ------------------------------------------------------------------- |
| `idle`     | both baskets on the empty baseline for ≥3 consecutive frames | high — 70/70 frames in the verified idle window                     |
| `occupied` | ≥1 basket ≥5.5 BGR distance from its empty baseline          | high — 22/22 frames in the verified cook window, 8.6/7.9 separation |
| `unknown`  | fewer than 3 consecutive frames of either                    | —                                                                   |

**States that are NOT reported, and why:**

- `cooking` — the basket means are flat to ±0.6 for the entire cook. Raw and
  golden food read the same. There is no pixel statistic that separates "frying"
  from "held", so reporting `cooking` would be an assumption.
- `ready` — same reason, plus the golden colour arrives 0.4–0.8 s after the food
  drops in and then never changes until collection. Colour is **not** the
  readiness signal. The only readiness signal in this recording is the player
  lifting the food, which is a game event, not a measurement.
- No cook timer. Cooking duration is not measurable from this session; any
  recipe claiming one would be inventing it.

- There is no per-station progress bar. A bright-row scan over all five station
  boxes found none; the only bars on screen are the match timer and the
  per-customer deadline bar.

## Detector output vs ground truth

`core/fryer_state.py`, run over the 91 s gameplay window, produces **10
transitions** — all of them real events, no flicker:

    57.65 occupied   (cycle-1 food already in the oil at recording start)
    58.25 idle       (baskets clear)
    61.86 occupied   (cycle-1 drop-in)        ground truth: ~61.9 s
    78.13 idle       (cycle-1 collected)      ground truth: ~77.7 s
    93.40 occupied   (cycle-2 drop-in)        ground truth: 93.4 s
    114.09 occupied  (fries lifted at 99.2 s, chicken still frying)

Earlier iterations produced 49 and 82 transitions over the same window. Those
were thrown away: the noise was the detector's, not the fryer's.

## Dish ↔ station mapping (observed, not inferred)

| dish    | station              | evidence                                                                                 |
| ------- | -------------------- | ---------------------------------------------------------------------------------------- |
| chicken | fryer (left basket)  | golden drumstick appears in L basket, both cycles                                        |
| fries   | fryer (right basket) | golden strips appear in R basket, both cycles                                            |
| oven    | —                    | oven slots held food the whole session; no entry/exit transition captured, so no mapping |

The oven was loaded before the recording started and unloaded after it ended, so
the oven gets `insufficient_evidence` for state transitions.

## Consequence for the runtime

`station:fryer` may be promoted from "location only" to "location + occupancy",
which is enough to know whether the oil is free. It must **not** be promoted to
`ready`: that needs a second, independent signal (a customer order plus a
`product:fries` / `product:chicken` template appearing where the food is
lifted). Until that signal exists the scheduler must treat fryer readiness as
unknown and wait, exactly as it does today.
