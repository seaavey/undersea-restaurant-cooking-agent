# Finished-dish sprite evidence — rec-20261122-132141

Source: same session as `docs/state_evidence_fryer.md`.
`logs/videos/cooking-fryer.mp4` (scrcpy record-only, 1600x720, 29.83 fps)
imported with `tools/record_session.py --fps 5` into
`logs/recordings/rec-20261122-132141` (873 frames, presentation timestamps).

Gameplay window **57.6 s – 148.4 s**. Interaction was fully manual; the agent
sent zero taps. Reproduce with:

```bash
.venv/bin/python tools/harvest_products.py logs/recordings/rec-20261122-132141
```

That writes `logs/product_harvest.json`. This file records what the pixels
showed and, more importantly, what they did **not**.

## The question

`CONTEXT.md` §3.9 and §6 leave fryer `ready` unprovable: basket colour goes
golden ~0.4 s after the food drops in and then stays flat, so colour cannot
separate "frying" from "finished". The proposed independent signal was a
`product:*` sprite appearing where food is lifted. This session was checked for
exactly that.

## What was found

Two counter sprites were templated from frames in which they are visibly
present. Both were scored **at their own fixed slot only** — a full-frame search
reports the best match anywhere on screen and would silently "find" a sprite in
an unrelated slot (this mistake is already recorded as a pitfall for station
templates).

| sprite                   | box (1612x720)      | score when present | best score when absent | margin     |
| ------------------------ | ------------------- | ------------------ | ---------------------- | ---------- |
| fries carton             | `(496,342,585,412)` | 0.851 – 1.000      | 0.763                  | **+0.088** |
| item in the chicken slot | `(389,400,471,460)` | 0.903 – 1.000      | 0.837                  | **+0.067** |

**Those margins are not the detector's accuracy.** The template is cut from a
frame in the same recording, so its own source frame scores 1.000 and the
"present" score range is forced upward. The honest numbers come from
_leave-one-window-out_ scoring: cut the template from one appearance, score a
**different** appearance, and compare against frames outside every appearance
(plus a 0.6 s guard band, because a hard threshold fragments one continuous
appearance into several windows).

| sprite                   | held-out min | background max | held-out margin | reading                                        |
| ------------------------ | ------------ | -------------- | --------------- | ---------------------------------------------- |
| fries carton             | 0.740        | 0.744          | **−0.005**      | **not separable** — no usable threshold exists |
| item in the chicken slot | 0.800        | 0.484          | **+0.316**      | separable; a real detector is possible         |

So only one of the two sprites is currently detectable across its own
appearances. The fries carton was the one whose _timing_ looked cleanest, which
is exactly why it needed the held-out check: clean timing concealed
non-separable pixels.

**Identity caveat.** The fries carton is unambiguous — a red/white carton with
golden strips, read the same way in every crop. The second sprite is _only_
known to be "a golden food item that appears in the slot left of the fryer after
the left basket empties". Reading zooms disagree on whether it is a cooked
drumstick on a plate or the station's chicken tray being refilled, so this
document does not name it as `product:chicken`. The tool's candidate is labelled
by slot, not by dish, for that reason.

Visibility windows:

| sprite  | window (s)      | duration | basket state at window open                   |
| ------- | --------------- | -------- | --------------------------------------------- |
| fries   | 78.13 – 78.74   | 0.60 s   | empty — 0.4 s after the right basket emptied  |
| fries   | 100.23 – 100.83 | 0.60 s   | empty — 0.81 s after the right basket emptied |
| fries   | 127.14 – 127.54 | 0.40 s   | empty — 0.80 s after the right basket emptied |
| fries   | 149.24 – 150.64 | 1.41 s   | **after the round ended, excluded**           |
| chicken | 114.29 – 134.98 | 20.69 s  | left basket emptied 0.4 s earlier, refilled   |
| chicken | 136.58 – 147.23 | 10.65 s  | left basket emptied 0.8 s earlier, refilled   |

Every in-game window opens **after** a basket emptying. There are 16
filled→empty edges in the session and no sprite window opens before one.

## The claim this supports, and the one it does not

`tools/harvest_products.py` reports:

- fries carton → `collection_locked_but_not_separable`
- item in the chicken slot → `collection_confirmation`

* **Supported:** both sprites are _timing_-locked to a basket emptying. Every
  in-game window opens within 2 s of an edge and after it; no window opens
  before one. A serve/collect action can in principle be confirmed after the
  fact.
* **Supported for the chicken slot only:** its pixels separate from background
  at held-out margin +0.316, so a threshold could exist.
* **NOT supported:** that either sprite predicts readiness. Neither ever appears
  while the cooking basket still holds food, so neither marks the moment cooking
  finished — by the time it is on screen the player has already acted.
* **NOT supported for the fries carton:** its pixels do not separate (−0.005).
  It was never a detector, only a position and a timing pattern.

This is a smaller result than "fryer `ready` is now provable", and it is
recorded as the smaller result on purpose. `core/fryer_state.py` still emits
only `idle`, `occupied`, `unknown`, and nothing in this evidence justifies a
`ready`.

## Why no `product:*` template was written

1. **Temporal.** The fries sprite is on screen for 0.4–1.4 s. ADB capture runs
   at ~1.3 fps (0.73 s median gap), so a live runtime would miss most
   appearances. Recording at ~30 fps is required to see it at all, which is the
   scrcpy path, not the ADB path the runtime uses.
2. **Not separable (fries).** Held-out margin is −0.005: there is no threshold
   that catches the sprite across its own appearances without also firing on
   background. Its clean _timing_ was real; its pixels are not.
3. **Not a template yet (chicken slot).** Held-out margin is +0.316, which is
   enough to say "a detector is possible" and not enough to ship one. One
   session, one lighting, one compression setting. The repo's rule is that a
   runtime template needs a state that survives frames other than the ones it
   was cut from — that means a second recording from a different session.
4. **Attribution unproven.** Both sprites sit close to the fryer, but neither
   was captured being _carried from_ the fryer to the counter. The link
   `sprite → fryer basket` is inferred from timing, not observed as a transfer.
   `CONTEXT.md` §9 still lists the ingredient order and station↔dish map as open
   questions.

## Limitations found while measuring

These are recorded because each one produced a wrong answer first:

- **Self-matching inflates every margin.** Scoring a recording with a template
  cut from that same recording makes the source frame score 1.000, so a "present
  vs absent" margin always looks positive. The +0.088 / +0.067 first reported
  here were artefacts of exactly this. Leave-one-window-out scoring turned the
  fries carton into −0.005.
- **A hard threshold fragments a continuous appearance.** The sprite animates,
  so frames dip under the cutoff and one appearance splits into several
  "windows". The frames in those gaps then get scored as background, which is
  the second way a legitimate sprite produces a negative margin. A 0.6 s guard
  band around each window is what separates "fragment of the sprite" from
  "actually background".
- **A "must stay empty ≥3 frames" filter deletes real collections.** In cycle 2
  the chicken is lifted and a fresh drumstick dropped in 0.4 s later, so that
  basket is empty for only two frames. Filtering that edge made the chicken
  sprite look unrelated to cooking. Every filled→empty edge is now reported with
  `refilled_after_s` instead.
- **`any_filled` is the wrong test for a dish-specific slot.** The chicken
  basket holds food almost continuously; using any-basket state made the _fries_
  slot look like it opened during a cook. Each candidate is now tied to the one
  basket it is cooked in, and stays `None` when that link is unproven.
- **Coincident events make "before/after" unreliable.** Collection and sprite
  spawn land in the same 0.2 s frame (the smallest lag seen is −0.2 s), so
  counting seconds either side of an edge cannot decide order. The only robust
  test is whether the sprite is ever visible while the cooking basket is filled.
- **The session-end screen repaints the counter.** The fries sprite "appears" at
  149.24 s, 0.8 s after the round ended ("Waktunya pulang kerja!", timer 0). A
  dark-band heuristic flagged four unrelated transitions, so the cutoff is the
  measured `GAMEPLAY_END = 148.4` rather than a guess.

## Consequence for the runtime

Nothing changes in `core/`. `station:fryer` keeps its proven `idle`/`occupied`
occupancy reading. `COLLECT_READY_ITEM` still cannot fire on live frames,
because the signal that would gate it is a sub-second sprite that the runtime's
~1.3 fps ADB path cannot reliably see, and its attribution to a station is
unobserved.

The untested path that this evidence _does_ open: the chicken-slot sprite
separates at +0.316 held-out, so a scrcpy-rate capture could use it to confirm a
collection after the fact. That needs a second recording — one where the food is
seen being lifted off the station and carried — before any threshold goes into
`assets/templates/`. The fries carton should not be pursued: at −0.005 it has no
separable pixels to threshold.
