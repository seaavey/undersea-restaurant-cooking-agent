# Serving and semantic verification

Serving uses a drag from finished food to the customer. The gesture itself is
measured: 36 real drags, minimum 234 ms, median 402 ms (`CONTEXT.md`), which is
why `config.yaml` sets `serve_gesture: drag` and `drag_duration_ms: 280`. What a
drag _proves_ about the order is weaker — see the verification rule below.

A whole-screen image difference is never accepted as proof that a serve
succeeded. The screen may change for unrelated reasons. `verify_serve` requires
a semantic change on the targeted customer's card: the card disappears, or the
requested food's outstanding count decreases (or any food decreases only when
the action has no item specified). Confidence below the configured floor rejects
the evidence.

Card disappearance stays **ambiguous**: a served card and an expired card look
identical in one after-frame, so it is reported as `unknown`, never counted as a
confirmed serve.

## Batch serving (drag only)

The detector already reads every customer card from one frame, but the executor
used to spend a post-gesture capture + detection per customer. On the 2026-11-23
round that cost a median 1.59 s per serve (0.69 s dispatch + 0.90 s verify) plus
a median 2.41 s gap before the next action; 20 customers left before being
served.

A batch is still one `SERVE_CUSTOMER` action, with
`params["serves"] = [{customer, item, source}, ...]`:

- **Planner** (`Planner._pick_serve`): collects up to
  `scheduling.max_serves_per_batch` (default 3) ready `(customer, item, source)`
  pairs, at most one serve per customer, each drawing a distinct point from
  `ready_sources[food]`. A dish that is ready without a recorded source point
  may use the anchor once. With only one pair, the action keeps the old
  single-target shape (`customer`/`item` fields, no `serves`).
- **Executor** (`ActionExecutor._execute_serve_batch`): maps every pair, checks
  every source, target and drag path against the safety guard **before sending
  anything** — one forbidden path refuses the whole batch. It also drops a
  second entry for the same customer and a second drag from the same plate (one
  after-frame cannot prove two hand-overs), and refuses a plan identical to the
  previous burst inside `dedupe_window_seconds`. Then it sends all drags in one
  `adb shell` call (`AdbController.drag_sequence`, gap
  `runtime.serve_batch_gap_seconds`) and captures once.
- **Agent** (`CookingAgent._confirm_serve`): re-detects the single after-frame
  and emits one verdict per attempted customer. Only customers whose card shows
  a semantic change are booked as delivered; the rest stay `unknown`.
- **Departures** (`CookingAgent._track_customer_exits`): every customer whose
  card vanishes is written once to `self.exits` as a `customer_exit` record
  carrying its own evidence. The record is the head count; the older lists are
  buckets inside it.
  - `delivered` — the agent booked this customer as served.
  - `ambiguous` — the agent dragged food at them and the verifier found the card
    already gone (`card_disappeared`). "Served" and "expired just then" are the
    same pixels.
  - `unserved` — nobody served them. This is what `metrics["abandoned"]` has
    always counted.

  **`abandoned: 0` does not mean nobody left.** On 2026-11-24 the agent logged
  98 departures across eight rounds with zero `abandoned`, because it drags at
  nearly every card before that card expires, so almost every exit is
  `ambiguous`. Use `metrics["exits"]` / `exit_summary` / the reconciler's
  `departures` for the head count. Measured over all 18 saved rounds: 252
  departures, 218 `ambiguous`, 34 `unserved`.

  Each record also stores `deadline_fill` — the card's own meter from the last
  frame it was visible, sampled while the card still exists — plus
  `deadline_confidence`. That is the only measured evidence separating "the
  agent was too slow" from "the order was already over": a fill at or below
  `scheduling.deadline_abandon_below` (0.05) means the order was about to
  expire. A card with no reading is recorded `None`, never a guessed urgency.
  The meter does read on real frames (5 of 5 saved gameplay cards, 0.030–0.095,
  confidence 0.64–0.67), but that sample is small — do not treat the fill
  distribution as calibrated yet.

  The mark covers exactly one departure observation: a card still visible on the
  next tick spends it, so a later exit in that recycled slot is judged on its
  own. Splitting these buckets without keeping a head count is what produced the
  misleading `abandoned: 0`; the departure record exists so that cannot recur.

- **Recreate**: with `runtime.recreate_on_serve: true` (the shipped config) each
  serve rebuilds its dish **immediately after that drag**, in the same
  `adb shell` call: drag → 80 ms pause → that station's refill taps → next drag.
  A burger handed to a customer is made again right away instead of waiting for
  the counter to run dry. Every refill tap is validated against `SafetyGuard`
  before any gesture is sent, so one forbidden rebuild point refuses the whole
  batch. With `recreate_on_serve: false`, or in the endgame `skip_recreate`
  window, a batch sends bare drags and names the dishes it did not rebuild in
  `recreate_skipped`.

A tap gesture is never batched: a tap cannot name which finished dish it picks
up, so `serve_gesture: tap` keeps the one-target path byte-for-byte.

Expected saving for three customers, computed from the measured components (not
yet measured on a live batch): sequential ≈ 3 × 1.59 s + 2 × 2.41 s ≈ 9.6 s;
batch ≈ one 3-drag burst (~1.2 s) + one verify (~0.90 s) ≈ 2.1 s. Treat that as
a projection until a recording shows the real burst.

## Evidence still missing

The drag timing is measured, but a **single drag tied to one card transition**
is not: the 2026-11-23 round recorded card deltas after the fact, so a card that
disappeared is `unknown`, not proof. To promote a serve to confirmed:

- record a manually served order with frames immediately before and after one
  gesture, the exact source point and drag path, and the card's item quantities;
- include a failed or rejected drag as a negative control;
- replay it and check that the card-level quantity transition lines up with the
  drag, not with the next action.

The same recording should also measure a real batch burst: whether the game
accepts three drags plus their refill taps in one ADB call, and how the cards
change after it. Until then `ready_sources` positions are trusted only as drag
origins, and the batch timing above is a projection.

Offline synthetic observations and community reports do not establish real
device behavior.
