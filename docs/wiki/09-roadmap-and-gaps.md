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

- [ ] Calibrate the ingredient shelf / stock indicators.
- [ ] Model "Bahan tidak tersedia: <item>" (observed in a real frame).
- [ ] Teach the scheduler to skip impossible orders instead of stalling.

## Phase D — "almost ready" signal

- [ ] Answer the open question: what tells a human to press the machine?
- [ ] If a countdown exists _after_ tapping: harvest digits 0–9 and add
      `timer:<station>` anchors (the code path already exists in
      `core/countdown.py`).
- [ ] If it does not: rely on `ProgressDrain` (progress ≥ 0.8, flat slope) and
      measure how reliable that is against recordings.

## Phase E — frame rate

Current capture ≈ 1.3 fps (screencap). For reaction-driven play:

- [ ] Prototype `adb shell screenrecord --output-format=h264` piped to ffmpeg.
- [ ] Or attach scrcpy's video stream and decode it.
- [ ] Measure end-to-end latency before switching the main loop over.

## Phase F — decision layer polish

- [ ] Multi-order parallelism: prove two stations can cook concurrently.
- [ ] Serve verification (customer disappears / card clears).
- [ ] Metrics: orders served per session vs max achievable.

## Phase G — Jev (optional, last)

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

| Capability                         | Status                            |
| ---------------------------------- | --------------------------------- |
| ADB control (capture, tap, launch) | works                             |
| Lobby entry + ticket reading       | works, tested on device           |
| Order/dish recognition             | works on live frames              |
| Deadline meter reading             | works, tested                     |
| Station detection                  | **not calibrated**                |
| Recipe execution                   | **blocked** (no validated recipe) |
| Ticket-safe bounded sessions       | works, tested                     |
| Recording → extraction → tracking  | works, tested                     |
| Full autonomous play               | **not achieved**                  |
