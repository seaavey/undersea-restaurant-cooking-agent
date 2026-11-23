# Roadmap & gaps

Ordered by what actually unblocks the next step. Nothing here is marked done
until it is verified on real frames.

## Phase A — finish calibration (blocking everything else)

- [ ] `station:*` templates for: fryer (2 baskets), grill (4 slots), oven (3
      doors), soft-serve, drink dispenser, bun basket.
- [ ] Per-station progress ROI as profile anchors `progress:<station>`.
- [ ] `product:*` templates for finished items (and `product:burnt`).
- [ ] Interaction anchors: ingredient shelf, assembly surface, plate/drop zone.
- [ ] Write them into `assets/profiles/itel_p661n_1612x720.yaml`, then promote
      to `assets/profiles/default.yaml` with `base_width: 1612`.

Evidence available: `assets/reference/stations/*.png` (reference crops) and
`logs/frames/long_all/` (34 frames of live gameplay).

## Phase B — learn one recipe, honestly

- [ ] Record the user cooking **one** dish start to finish (passive recording).
- [ ] Derive the operation sequence + measured `wait` seconds from that clip.
- [ ] Replay the recipe against the recording; only then set `validated: true`.
- [ ] Repeat for the other five dishes.

Do not write recipes from imagination. `example_burger.yaml` is documentation.

## Phase C — ingredient availability

- [x] Model "Bahan tidak tersedia: <item>" (`observations.shortages`,
      `WorldState.shortages`), with bounded backoff instead of retrying the same
      impossible action.
- [ ] Calibrate the `shortage:*` template so the banner is actually detectable.
- [ ] Calibrate the ingredient shelf / stock indicators.

## Phase D — "almost ready" signal

- [ ] Answer the open question: what tells a human to press the machine?
- [ ] If a countdown exists _after_ tapping: harvest digits 0–9 and add
      `timer:<station>` anchors (the code path already exists in
      `core/countdown.py`).
- [ ] If it does not: rely on `ProgressDrain` (progress ≥ 0.8, flat slope) and
      measure how reliable that is against recordings.

## Phase E — frame rate

Current capture ≈ 1.3 fps (screencap). For reaction-driven play:

- [x] Measure the offline pipeline honestly (`tools/benchmark_capture.py`, see
      `15-performance-baseline.md`): detection is no longer the bottleneck.
- [ ] Prototype `adb shell screenrecord --output-format=h264` piped to ffmpeg.
- [ ] Or attach scrcpy's video stream and decode it.
- [ ] Measure end-to-end latency before switching the main loop over.

## Phase F — decision layer polish

- [x] Multi-order parallelism: scheduler tracks per-slot busy state and refuses
      duplicate cooking on the same slot.
- [x] Recipe→station compatibility (a soda recipe can never be dispatched to a
      grill).
- [x] Multi-item / repeated-quantity orders (`OrderItem`).
- [x] Serve verification via order-card deltas (`core/action_verification.py`);
      a whole-screen diff is rejected.
- [ ] Prove two stations cook concurrently on real frames.
- [ ] Metrics: orders served per session vs max achievable.

## Phase G — Jev (optional, last)

- [x] Fix the choice contract: the model now answers with a candidate id that
      the client validates against the ids actually offered (previously the
      action-type check and the candidate-id match could never agree, so Jev
      always fell back).
- [ ] Add API key, enable for ambiguous states only.
- [ ] Measure whether it improves outcomes versus the deterministic scheduler.
- [ ] Keep the fallback path tested.

## Explicitly out of scope

- Root, game-file modification, memory injection, anti-cheat bypass, network
  manipulation.
- Automatic purchase, top-up, or any transaction confirmation.
- Static coordinate macros that ignore screen state.

## Open questions (blocked on the user)

1. What visual cue says "press now" to a human player?
2. Which station produces which dish?
3. Is assembly required, and in what order?
4. Does an unavailable ingredient have a substitute, or is the order lost?
5. Is the top bar a countdown or a session progress bar?
6. Does the card meter map linearly to seconds?

## Honest status summary

| Capability                         | Status                                    |
| ---------------------------------- | ----------------------------------------- |
| ADB control (capture, tap, launch) | works                                     |
| Lobby entry + ticket reading       | works, tested on device                   |
| Order/dish recognition             | works on live frames                      |
| Multi-item / quantity orders       | modelled + tested offline                 |
| Deadline meter reading             | works, tested                             |
| Detection performance              | 127 ms/frame offline (measured)           |
| Station detection                  | **not calibrated**                        |
| Station compatibility / capacity   | logic works, needs station templates      |
| Recipe execution                   | **blocked** (no validated recipe)         |
| Serve verification                 | semantic proof implemented, unproven live |
| Shop state (read-only)             | implemented, **no shop data yet**         |
| Ticket-safe bounded sessions       | works, tested                             |
| Recording → extraction → tracking  | works, tested                             |
| Full autonomous play               | **not achieved**                          |
