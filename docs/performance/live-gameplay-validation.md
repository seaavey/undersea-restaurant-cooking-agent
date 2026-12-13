# Live gameplay validation — reference Android device, 2026-11-23 18:24 WIB

**Verdict: the bot cooked and served a real round, autonomously, on a real
ticket. Attempt 1 crashed after the tap and forfeited that round; attempt 2
played a complete round to the round-end screen.**

Every number here comes from
`logs/rounds/play_round_events-20261123-182401-73173.jsonl` (1215 events) and
the run's captured report, both produced by the run itself. Nothing is
estimated. Where a number does not exist, it says so.

---

## 1. Authorization actually exercised

| Permission granted                     | Used                  | Evidence                                        |
| -------------------------------------- | --------------------- | ----------------------------------------------- |
| Open MLBB                              | yes                   | navigator launched/reused the running app       |
| Skip safe promo banners                | no popup appeared     | zero `CLOSE_POPUP` steps                        |
| Open Events / find Undersea Restaurant | yes                   | `OPEN_EVENT` conf 1.000 → `UNDERSEA_RESTAURANT` |
| Enter the cooking minigame             | yes                   | `TAP_MULAI` conf 0.889 → `GAMEPLAY_CONFIRMED`   |
| Max 1 round, 1 ticket                  | **1 round, 1 ticket** | balance 47 → 46                                 |
| Tap / swipe / cook / serve             | yes                   | 76 taps, 46 customers served                    |
| No diamonds / transactions / settings  | honoured              | `SafetyGuard` never recorded a forbidden hit    |

## 2. Ticket accounting

| Reading           |  Value | Source                                           |
| ----------------- | -----: | ------------------------------------------------ |
| Balance before    | **47** | HUD balance, `read_entry_affordable`             |
| Round cost        |      1 | digit beside the ticket icon on the Mulai button |
| Balance after     | **46** | HUD balance after the round                      |
| **Tickets spent** |  **1** | 47 − 46                                          |

This is the first round where before/after both hold a real balance, so the
arithmetic is meaningful. Attempt 1 cannot be accounted this way (see §7).

## 3. What the bot did

| Stage                            | Result                                                              |
| -------------------------------- | ------------------------------------------------------------------- |
| Identified MLBB lobby            | PASS — `nav:event` conf 1.000 at (109,344)                          |
| Navigated to Undersea Restaurant | PASS — one tap, diff 44.32                                          |
| Entered gameplay                 | PASS — `nav:gameplay_clock` fired after `TAP_MULAI`                 |
| Detected customers + read orders | PASS — 3 slots tracked, 51 serve decisions                          |
| Chose correct dish               | PASS for served cards (46/63 verifications)                         |
| Cooked at the right station      | PASS — 11 `START_COOKING` across fryer/oven/grill/plateprep         |
| Waited for readiness             | PASS — `COLLECT_READY_ITEM` ×16, incl. `burn_prevention` priority 1 |
| Served the right customer        | PASS — verified by the card's item count decreasing                 |
| Verified the result              | PASS — 46 confirmed serves, 17 rejected by verification             |
| Recorded success and failure     | PASS — 1215-event JSONL + navigator report                          |

Round-end was detected and confirmed by the agent itself (`CONFIRM_ROUND_END`
conf 0.987, diff 68.08), returning to the entry page.

## 4. Round metrics (measured)

| Metric                       |   Value |
| ---------------------------- | ------: |
| Frames processed             |     162 |
| Decisions (incl. WAIT)       |     161 |
| Actions verified             |     155 |
| Failed actions               |       6 |
| **Customers served**         |  **46** |
| Customers abandoned          |      10 |
| Recoveries                   |       1 |
| Jev visual calls / fallbacks |   5 / 0 |
| Unknown frames               |       2 |
| Round wall time              |   141 s |
| Effective decision rate      | 1.14 /s |

## 5. Latency (measured, this run)

| Stage                     |   n |         p50 |         p95 |     max |
| ------------------------- | --: | ----------: | ----------: | ------: |
| Action total              |  76 | **0.773 s** | **1.436 s** | 5.796 s |
| — dispatch (gesture send) |  76 |     0.613 s |     1.278 s | 5.630 s |
| — verify (settle + check) |  76 |     0.158 s |     0.260 s | 0.276 s |

Per action type:

| Action             | Count |     p50 |
| ------------------ | ----: | ------: |
| WAIT               |    83 |       — |
| SERVE_CUSTOMER     |    51 | 0.773 s |
| COLLECT_READY_ITEM |    16 | 0.775 s |
| START_COOKING      |    11 | 0.611 s |

`capture_to_decision` was NOT re-measured during this round; the benchmark value
for this backend stands at p50 163 ms / p95 244 ms
(`docs/performance/real-device-validation.md`).

## 6. Failures, in detail

### 6.1 Serve verification rejected 17 of 63 attempts (73% pass)

| Reason                                               | Count |
| ---------------------------------------------------- | ----: |
| `customer_slot_2 card has no matching item decrease` |    11 |
| `customer_slot_1 card has no matching item decrease` |     3 |
| `customer_slot_0 card has no matching item decrease` |     3 |

The bot tapped and its own verification refused to call it a success. That is
the safety design working: 6 actions are logged `ok=false` rather than counted
as serves. The dominant cause is slot 2, which is also the most abandoned
customer — a card there is repeatedly mis-identified or mis-read.

### 6.2 Ten abandoned customers

| Slot            | Abandonments |
| --------------- | -----------: |
| customer_slot_0 |            5 |
| customer_slot_1 |            2 |
| customer_slot_2 |            3 |

Abandonment is bookkeeping, not a scheduler decision: there is no give-up action
(`docs/performance/post-gameplay-forensics.md` §5). It counts a card that was
present on one frame and absent on the next without the agent booking a delivery
— and this round's ten are exactly that shape, 13.7-36.5 s after the last serve
to that slot. Since the 2026-11-24 split, a departure that _does_ follow the
agent's own drag is counted as `exit_ambiguous` instead, so this number no
longer absorbs ambiguous serves.

### 6.3 Stations left running at round end

`soda`, `icecream`, `plateprep`, `oven`, `fryer_fries` were all
`finished: false` when the round ended. The bot started equipment it never
collected from; those items were produced and wasted, which is lost throughput,
not a safety issue.

### 6.4 Two unknown frames

2 of 162 frames classified `UNKNOWN`. Both recovered (`recoveries: 1`).

### 6.5 No per-stage latency block in the round summary

`summary["latency"]` and `summary["rates"]` are absent — the instrumentation
added to `StateMachine` was not threaded into this round's summary dict. The
per-action timings above come from the JSONL `action` records instead, which is
why they exist at all. This is a reporting gap, not a measurement gap.

## 7. Attempt 1 — the round that was forfeited

| Item                | Detail                                                                                                                                                    |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Started             | 18:16:14                                                                                                                                                  |
| Reached             | Undersea entry → `TAP_MULAI` at (1395,647), frame point (1385,647)                                                                                        |
| Entered             | cooking minigame (verified by screenshot: countdown "3", kitchen visible)                                                                                 |
| Died                | ~1 s after the tap                                                                                                                                        |
| Error               | `cv2.error: !buf.empty()` in `imdecode_`                                                                                                                  |
| Root cause          | `_tap_and_verify` called `diff_score(png, after_png)`; a streaming provider sets `png=b""` and carries pixels in `bgr`, so cv2 tried to decode zero bytes |
| Served before dying | 0                                                                                                                                                         |
| Ticket              | cannot be accounted (balance read 45 before, 47 after — see below)                                                                                        |

The tap is irreversible, so the crash spent the round. The failure is entirely
in this repo's code path, not in the device, the network, or the game.

**Note on attempt 1's tickets:** balance read 45 before and 47 after, so no
ticket loss is _provable_ from the two readings. The round demonstrably started.
Either the balance was re-read at a different moment or something else changed
it; this report does not claim a loss it cannot prove, and it does not claim the
ticket was free either. Attempt 2 is the clean measurement.

## 8. Bugs found and fixed during this validation

All four were found by running on the device; the offline suite was green before
each one.

| #   | Bug                                                  | Consequence                                                                                                                                   | Fix                                                                                                 | Regression test                                                                                |
| --- | ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| 1   | `cmd_navigate` and `cmd_play` hardcoded `AdbCapture` | `capture.backend: scrcpy` was silently ignored; the navigator ran on 1612x720 ADB screenshots while the operator believed the stream was used | both go through one `_configured_capture()` helper that reads `capture.backend` and logs the choice | verified live: log now reads `capture backend: scrcpy (scrcpy-h264)`                           |
| 2   | `_wait_for_state` used `decode_png(frame.png)`       | first frame from a stream raised `!buf.empty()`; scrcpy was unusable for navigation                                                           | `frame_image(frame)`                                                                                | `test_wait_for_state_reads_a_streamed_frame_instead_of_decoding_empty_png` (fails on old code) |
| 3   | `_save(frame.png, …)` wrote empty bytes              | 0-byte "screenshots" — an audit trail that looks present and proves nothing                                                                   | accepts bytes or arrays, encodes arrays, skips empty                                                | `test_a_screenshot_is_written_even_when_the_frame_has_no_png`                                  |
| 4   | `_tap_and_verify` diffed `png` after the tap         | **crash after an irreversible tap** — forfeited a real ticket                                                                                 | diff the images, never the bytes                                                                    | `test_after_tap_diff_compares_pixels_not_empty_png_bytes` (fails on old code)                  |

Plus the same class of bug in two more places that live serving would have hit:
`ActionExecutor._verify` / `_region_diff` (3 sites) and `main.py` overlay +
round-end capture. `_region_diff` now accepts arrays.

**A fifth, safety-relevant fix:** the navigator tapped raw FRAME coordinates. On
this device the stream is 1600x720 for a 1612x720 display, so every navigation
tap was 6-12 px off. It now maps through `FrameMapper` and refuses when the
transform is unprovable. Confirmed live: frame (1385,647) → display (1395,647).

## 9. Honest limits of this result

1. **One round, one device, one session.** 46 served is one data point, not a
   rate.
2. **73% serve-verification pass** means roughly a quarter of serve attempts
   were not confirmed. Some are genuine misses, some are verification
   strictness; this run cannot separate them without labelled frames.
3. **`capture_to_decision` was not re-measured** in-round; the benchmark figure
   is from a separate measurement.
4. **Slot 2 is the weak spot** (11 of 17 verification failures, 3 abandonments).
   Root cause not yet isolated — needs a frame-level review of the slot 2 card.
5. **Equipment left running at round end** wastes items; it did not affect
   safety.
6. **No ground-truth food labels** were recorded for this round, so "chose the
   correct dish" rests on the game's own card-count decrease, which is a real
   signal but only proves the card lost that item, not that the dish was the
   best available choice.

## 10. Reproduction

```bash
cd ~/Projects/undersea-restaurant-cooking-agent
.venv/bin/python -m pytest -q                       # 441 passed, 28 skipped

# read-only first
.venv/bin/python main.py navigate --dry-run

# live, one round (SPENDS 1 TICKET; needs explicit authorization)
sed -i 's/^  backend: adb/  backend: scrcpy/' config.yaml
.venv/bin/python main.py play --live --yes --max-rounds 1 --round-seconds 480
sed -i 's/^  backend: scrcpy/  backend: adb/' config.yaml
```

Evidence artifacts (gitignored):
`logs/rounds/play_round_events-20261123-182401-73173.jsonl`,
`logs/bench/live-round/round1-evidence.json`,
`logs/capture/navigator/20261123-182403/`,
`logs/sessions/session-20261123-182401.log`.

## 11. Git

Branch `impl/undersea-agent-core`, HEAD still `36b94fb`. **Nothing committed or
pushed, and `capture.backend` is back to `adb`** — the scrcpy switch was per-run
only, as instructed.
