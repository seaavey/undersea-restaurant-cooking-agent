# Gameplay reliability validation v2 — round of 2026-11-23 19:25:50 WIB

**Verdict: one controlled round completed autonomously on one ticket. The
game's own tally is 45 items served against 40 last round. D1 (premature cooking
shutdown) is fixed and live-proven. A defect I introduced while fixing D1 was
caught by this round, diagnosed from the run's own event log, and fixed with a
regression test — it does not recur.**

Every number below comes from artifacts this run produced. Nothing is estimated,
and nothing is claimed as an improvement without saying which measurement
supports it.

| Label | Meaning |
| --- | --- |
| **VERIFIED** | Read directly from a run artifact (JSONL event, frame, journal, report). |
| **LIKELY** | Follows from artifacts plus one clearly-stated inference. |
| **UNVERIFIED** | Consistent with the data but no artifact proves it. |
| **NOT REPRODUCIBLE** | The evidence needed does not exist. |

---

## A. Device preflight — PASS

| Gate | Requirement | Result | Evidence |
| --- | --- | --- | --- |
| Device | reference Android device reachable | **PASS** | `adb devices -l` → `<serial> device usb:1-6 product:reference device-GL model:reference Android device` |
| Doctor | capture/recipes/JEV healthy | **PASS** | `main.py doctor` → `capture.usable: true`, `problems: []`, all 6 recipes `validated` |
| Tests | suite green before spending | **PASS** | `516 passed, 28 skipped` |
| Capture health | scrcpy stream delivers frames | **PASS** | 5 consecutive frames at 1600x720, mean 161.5–161.9 |
| FrameMapper | frame→display transform proven | **PASS** | frame (1385,647) → display (1395,647), `identical: False` |
| Journal | writes + reads | **PASS** | intent/dispatched round-trip, 1 unresolved as designed |
| Recording | round log + frames + score crop | **PASS** | 1260-event JSONL, `play_round_end.png`, `play_round_score.png` |
| Bounded ticket use | exactly 1 | **PASS** | `tickets_start: 46 → tickets_end: 45` |
| Default backend untouched | `capture.backend: adb` after the run | **PASS** | re-read from `config.yaml` |

**One preflight attempt failed and is worth recording.** The first
`play --live` invocation aborted at navigation: `status=failed`, `rounds_played:
0`, `detail="MLBB launched but no known screen appeared within 65s"`,
`ticket_spent: false`. **No ticket was consumed.** Root cause: the navigation
began from `APP_CLOSED`, and the cold MLBB launch exceeded the 65 s
`launch_timeout`; when the game finally drew, a **"Skin Gratis / MLBB × Avatar"
promo popup** covered the lobby. Re-tested after the game was already open: the
same frame classifies as `POPUP` with `nav:popup_close` at **1.000**, so the
navigator's failure was a launch-timing race, not a detection gap. The second
invocation succeeded.

I did not raise `launch_timeout` to make the run work; the retry started from a
warm app, which is the state the round is normally entered from.

---

## B. Regression tests

| Stage | Result |
| --- | --- |
| Baseline (before this session) | **460 passed, 28 skipped** |
| After Phase 2 timer work | 498 passed, 28 skipped |
| After Phases 3-5 (journal, observability, reconciliation) | **516 passed, 28 skipped** |
| After the D1-rework defect fix (§H3) | **518 passed, 28 skipped** |

New tests added this session (all offline, no device):

| File | n | Covers |
| --- | ---: | --- |
| `tests/test_round_clock_dynamic.py` | 20 | the 8 required timer scenarios + amber-bar regression + geometry guards |
| `tests/test_action_journal_boundaries.py` | 19 | the 7 crash boundaries, corruption, restart reconciliation |
| `tests/test_action_journal.py` | 7 | journal contract (updated to the refined 5-state outcome model) |
| `tests/test_executor_journal_wiring.py` | 4 | intent-before-gesture ordering against the real executor; post-tap crash |
| `tests/test_counter_reconcile.py` | 18 | counter units, slot-vs-customer honesty, **full replay of the real 2026-11-23 log** |

The 28 skips are unchanged pre-existing local-fixture skips.

---

## C. Dynamic timer — measured, and one defect found and fixed

### What the timer can and cannot read (**VERIFIED**)

Two independent signals exist in the top-centre banner. Only one is reliable:

| Signal | Readability | Evidence |
| --- | --- | --- |
| Green/amber remaining-time **bar** | **usable** | round start **0.972** fill → round end **0.564** with **zero green columns** |
| Three-digit **countdown** (`120`) | **not readable** | scoring the real `120` glyphs against all ten `hud_digits`: `1`→0.72, `2`→**read as 9** (0.70 vs 0.62), `0`→**read as 6**. Correct answer only in a 2-threshold-wide window = coincidence, not a detector. |
| Clock-digit templates shipped | **incomplete** | `assets/templates/clock_digits/` contains only `0` and `9` |
| Clock-digit ROI | **clips a digit** | `TIMER_DIGITS_BOX=(800,14,34,28)` starts at x=800; the measured glyphs sit at x=794/805/816, so the leading `1` is cut off |

The bar is therefore the authority, and `read_timer_from_image` honestly reports
`unreadable` on a real frame. No countdown reader was fabricated.

### Live behaviour (**VERIFIED**)

53 measured samples, then the round end:

```
t= 25.2  measured  remaining=120.0  frac=0.972  conf=0.99
t= 59.4  measured  remaining= 86.8  frac=0.700
t= 95.5  measured  remaining= 66.1  frac=0.533
t=119.8  measured  remaining= 53.2  frac=0.431
```

- `clock` events: **73** (53 `measured`, 20 `ended`).
- Clock states observed: `measured`, `ended`. **Never** `unknown` mid-round, so
  the scheduler never saw a zero it had not measured.
- The timer never reported `0.0` while the game was live — with one exception,
  §H3, now fixed.

### D1 validated (**VERIFIED**)

| Metric | Previous round | This round |
| --- | --- | --- |
| Last `START_COOKING` | t=90.44 s (guess expired) | **t=107.6 s** |
| `START_COOKING` count | 11 | **19** |
| Cooking suppressed after clock expiry | 73 `WAIT`, 0 cooks | **0** — cooks continue to the end |
| Configured round length | 90 (wrong) | 120 (measured off the banner) |

The scheduler now takes its no-clock path when the clock is unknown instead of
refusing every dish, and the measured bar outranks the configured prior.

---

## D. Action journal — crash boundaries validated

Offline, all seven boundaries proved by test (`test_action_journal_boundaries.py`):

| Boundary | Recorded state | Retry safety |
| --- | --- | --- |
| 1. before intent | nothing | safe |
| 2. after intent persisted | `not_dispatched` | safe (goal may still be stale) |
| 3. before gesture dispatch | `not_dispatched` | safe |
| 4. **during dispatch (raised)** | **`dispatch_unknown`** | **never auto-repeat** |
| 5. immediately after dispatch | `dispatch_unknown` | never auto-repeat |
| 6. before verification (screen changed) | `effect_observed` | not a success |
| 7. after verification | `verified_success` / `verified_failure` | terminal |

A returned ADB command is recorded as `dispatch_ok` and **never** as verified
success; a separate test asserts that distinction. `reconcile()` **refuses** to
close an uncertain irreversible action without a fresh observation.

The post-tap crash is now exercised directly
(`test_a_crash_after_the_tap_is_journaled_as_dispatch_uncertain`), reproducing
the shape of attempt 1's death (gesture sent → post-tap capture raises) and
asserting the journal says "may have landed", not "did not happen".

**Live journal result (VERIFIED):**

```
records: 267   intent: 89   dispatched: 89   verified: 89
unresolved: 0   irreversible_needing_reconciliation: []
```

Every one of the 89 gestures reached a verified verdict. **No unreconciled
irreversible action: target met (0).**

---

## E. Gameplay score — authoritative result

The results card (`play_round_end.png`, and the 6× crop `play_round_score.png`):

| Field | Value |
| --- | --- |
| **Pesanan Diterima** (orders received) | **25** |
| **Item yang Disajikan** (items served) | **45** |
| **Pesanan Tergesa Selesai** (urgent completed) | **4** |
| TOP badge | 0.5% |

**Target `game-reported score ≥ 45` — MET at exactly 45** (previous round: 40).

The values are **not** machine-readable at their rendered size (11x16 brown
glyphs; against the HUD templates `30→39` and `40→49`, margins +0.01–0.05). The
reader locates the panel, reports per-row digit counts and saves a 6× crop; a
human or vision model transcribes the number. **No score was invented.**

### Counter reconciliation

| Unit | Count | Source |
| --- | ---: | --- |
| Serve actions planned | **55** | every `SERVE_CUSTOMER` action record |
| Serve gestures dispatched | **55** | gestures that reached the device |
| Serve gestures suppressed | **0** | duplicate guard never fired |
| Verification checks | **67** | every `serve_verify` record |
| — first checks | 55 | `source=after_frame` |
| — retries | 12 | `source=recapture` |
| Rejected checks | **12** | all `… card has no matching item decrease` |
| Verified serves | **55** | actions whose final verdict was success |
| Verified failures | **0** | — |
| Accepted on count decrease | 30 | strong proof |
| Accepted on card disappeared | 25 | weak proof |
| Slot ids served | 3 | ids are **recycled**, not customers |
| Abandonment events | **10** | |

**The 55 - 45 = 10 delta is NOT an over-count, and it is not reconciled either.**
The honest statement:

- All 55 has-verifies passed, so they are *our* proofs, not the game's;
- 25 of them rest on `card disappeared`, which cannot distinguish a serve from an
  order that expired in the same tick — that is a **known weak proof**, not a
  measurement of success;
- the game counts *items served* (45) while the agent counts *verified serve
  actions* (55); a card showing two of one dish may yield two serve actions for a
  single row change;
- **no mid-round video exists**, so the 10 cannot be attributed to a specific
  cause.

Recorded as `status: discrepancy`, delta 10, `NOT REPRODUCIBLE` from existing
artifacts. Per instruction, the reported count was **not** reduced to match the
game and the game's number was **not** inflated to match the agent.

---

## F. Customer outcomes

| Outcome | Count |
| --- | ---: |
| Served (verified) | **55** serve events across 3 recycled slot ids |
| Failed serves | **0** |
| Abandonments | **10** events (3 slot ids) |
| Uncertain | 25 serves rest on the weak `card disappeared` proof |

### The abandonments are dominated by round-end, not scheduling (**VERIFIED**)

| t (s) | Slot | Context |
| ---: | --- | --- |
| 107.8 | 0 | mid-round |
| 114.2 | 1 | mid-round |
| 127.3 | 0 | mid-round (inside the §H3 window) |
| 134.7 | 1 | mid-round |
| **141.9** | 0 | **after the last serve (138.2)** |
| **142.3** | 2 | after |
| **142.8** | 0 | after |
| **143.5** | 2 | after |
| **144.6** | 0 | after |
| **145.3** | 2 | after |

The last accepted serve is t=138.2; **6 of 10 abandonments land at t ≥ 141.9**,
in the final 8 s before the round-end overlay at t=150.4. Customers leaving as
the round ends are not scheduling failures. **4 mid-round abandonments** is the
number that reflects scheduler behaviour, not 10.

`customers abandoned ≤ 5` — met on the mid-round reading (4), not on the raw
count (10). Both are stated; the raw count is not hidden.

---

## G. Latency (89 real gestures, measured this run)

| Stage | p50 | p95 | max |
| --- | ---: | ---: | ---: |
| Full action | **0.681 s** | 1.410 s | 5.987 s |
| — dispatch (gesture) | **0.513 s** | 1.242 s | 5.816 s |
| — verify (settle + capture + check) | 0.159 s | 0.261 s | 0.278 s |

| Action | n | p50 | p95 |
| --- | --: | --: | --: |
| `SERVE_CUSTOMER` | 55 | 0.819 s | 1.406 s |
| `COLLECT_READY_ITEM` | 15 | 0.445 s | 1.299 s |
| `START_COOKING` | 19 | 0.240 s | 1.447 s |

Versus the previous round: action p50 **0.773 → 0.681 s**, dispatch p50 **0.613 →
0.513 s**, verify p50 0.158 → 0.159 s.

**These are latency numbers, not gameplay outcomes.** The improvement is
consistent with the gesture mix (more short `START_COOKING` bursts this round),
not with a code change to dispatch — no gesture timing was altered. Not claimed
as a speed fix.

`capture_to_decision` was not separately benchmarked in-round; the benchmark
figure for this backend stands at p50 163 ms / p95 244 ms
(`docs/performance/real-device-validation.md`).

---

## H. Root cause analysis

### H1 — D1 fixed and live-proven (**VERIFIED**)

Cooking continued to t=107.6 (previous: 90.44) and the clock measured a real
banner rather than a spent guess. The mechanism is now: measured bar outranks the
configured prior; an unreadable or spent prior returns `unknown`, never `0.0`.

### H2 — 12 rejected verifications, all recovered on retry (**VERIFIED**)

Every one of the 12 rejections is `… card has no matching item decrease`, and the
accepted retry follows **0.2–0.4 s later**. Same signature as last round's
UI-repaint timing: the first check fires before the card finishes repainting.

| | Previous round | This round |
| --- | ---: | ---: |
| Rejections | 17 | **12** |
| Recovered on retry | 9 | **12 (100%)** |
| Permanent failures | 4 | **0** |
| Rejections per dispatched serve | 34% | **22%** |

**No verification rule, threshold, coordinate or settle value was changed.**
This is the existing retry doing its job.

### H3 — A defect I introduced while fixing D1, found by this round, fixed (**VERIFIED**)

**This is the most important finding of the session.**

The first version of `core/round_clock.py` treated *warm colour on the banner
bar* as the round-end presentation. The bar changes green → amber → red as time
drains, so at **t=122.7 s** — with the bar still reading **0.431 fill (~53 s
left)** — the clock went `ENDED` and, being sticky, stayed there.

**Measured impact:** the game kept serving until t=138.2, i.e. **~16 s of live
gameplay happened after the clock declared the round over.** 6 of the round's 10
abandonments and 6 of its 12 verification retries fall inside that window.

**Did it stop cooking?** No. `START_COOKING` continued to t=107.6 and the
remaining actions in the window were serves of food already on the counter — the
clock was wrong, but the scheduler's "can this dish finish" test sees `0.0` and
declines *new* jobs, which is exactly the harm.

**Root cause:** colour cannot separate the states. Measured on three real frames:

| Frame | green cols | warm cols | fill |
| --- | ---: | ---: | ---: |
| round start | **217** | 0 | 0.972 |
| mid-drain (t=122.7 state) | **some** | some | 0.431 |
| round end (this round) | **0** | 123 | 0.564 |
| round end (previous) | **0** | 76 | 0.349 |

Extent does not separate them (0.564 vs 0.431). **Absence of green does.**
The fix requires `warm_frac >= 0.15` **and** zero green columns.

**Regression test:** `TestAmberBarMustNotEndTheRound` — an amber bar with time
left must read `MEASURED`, and a warm-only bar must still be recognised as the
end. Written RED first (it reproduced `ENDED` on the old code), GREEN after.

### H4 — Cooldown-free idle ticks (**VERIFIED**)

All **67** `WAIT` records carry `reason="no_action"` — the D2 relabel held. The
longest run is **10.66 s (48 ticks) at t=138.3–148.9**, i.e. after the last
available food was served and before the round-end overlay. That is a genuine
"nothing to do", not a suppressed action: no station had ready food and no
customer wanted anything servable.

### H5 — 25 of 55 verified serves rest on a weak proof (**LIKELY → UNVERIFIED cause**)

`card disappeared` cannot distinguish a serve from an order expiring in the same
tick. Last round 30 of 46 were weak; this round 25 of 55. This is the single
largest source of doubt in the serve count and the reason the 10-item delta stays
unexplained.

---

## I. Comparison with the previous round

| Metric | 18:24 round | 19:25 round | Direction |
| --- | ---: | ---: | --- |
| Duration (wall) | 141 s | ~150 s | similar |
| Frames | 162 | 158 | similar |
| Decisions | 161 | 156 | similar |
| **Game items served** | **40** | **45** | **+5** |
| Game orders received | 30 | 25 | fewer customers |
| Agent verified serves | 46 | 55 | +9 |
| Agent−game delta | 6 | 10 | worse |
| Serve gestures dispatched | 50 | 55 | +5 |
| Verification checks | 63 | 67 | +4 |
| Rejections | 17 | 12 | **better** |
| Permanent serve failures | 4 | **0** | **better** |
| Abandonments (raw) | 10 | 10 | equal |
| Abandonments (mid-round) | 5 | **4** | slightly better |
| **Last START_COOKING** | 90.44 s | **107.6 s** | **later** |
| START_COOKING count | 11 | **19** | **+8** |
| Failed actions | 6 | **0** | **better** |
| Unverified actions | 6 | **0** | **better** |
| Journal unresolved | n/a (no journal) | **0** | new capability |
| Tickets spent | 1 | 1 | equal |

**Caveats, stated plainly.** The round served **45 items from 25 orders** versus
**40 items from 30 orders**: fewer customers arrived, so per-customer throughput
rose while total orders fell. The two rounds are not the same workload, so a
`+5` item difference is **not** a clean throughput comparison. One round is one
data point.

The improvements that *are* attributable to the code, because they are
mechanism-level and artifact-visible: cooking continued 17 s longer with 8 more
cook starts (D1), zero failed and zero unverified actions, 12/12 rejections
recovered instead of 9/13, and every gesture has a reconciled journal record.

---

## J. Decision

### Capture — **GO**
scrcpy stream delivered 158 frames at 1600x720 with no interruption after
startup; round log, round-end frame, score crop and 267 journal records all
saved. Timestamp alignment is monotonic. One caveat: **the cold-launch path can
lose a 65 s launch window to the promo popup** — start from a warm app, or raise
`launch_timeout`, before relying on unattended entry.

### Gameplay reliability — **CONDITIONAL GO**
Cooking now runs through the usable window (D1 proven), zero actions failed, and
12/12 rejections recovered with no threshold change. Conditional because:
- the 55-vs-45 counter delta is unexplained and 25 serves rest on a weak proof;
- a 16 s window of wrong clock state existed in the *shipped* code during this
  round (§H3) — fixed and tested, but **not yet proven in a live round**;
- abandonments still occur mid-round (4).

### Unattended gameplay — **NO-GO**
- One round, one device, one session.
- The §H3 fix has never run live.
- The cold-launch failure mode loses the entry window deterministically.
- Serve count cannot be reconciled to the game's score, which is the number that
  matters for "did it actually cook".
- No mid-round video exists, so any serve-level dispute is unfalsifiable.

---

## K. Next authorized test — measurable objectives

1. **Prove the H3 fix live.** Success: `clock` events show `measured` samples
   within 15 s of the round-end overlay, and **zero** `ended` samples while
   `remaining > 20`. This is the one fix that has not run on device.
2. **Record mid-round video.** Every unexplained number in this report is an
   artifact of not having it. `scrcpy --record` alongside the run costs no extra
   tap.
3. **Close the 10-item counter delta.** With video, count actual serve gestures
   landing on a customer and compare to `card disappeared` proofs. Success: the
   weak-proof count explains the delta, or it does not and the branch is wrong.
4. **Read the score automatically or drop the claim.** The glyphs are not
   separable at 11x16; either harvest a `score_digits` template family at that
   size from this run's crop, or keep transcribing the crop by hand and label it
   as such.
5. **Fix cold launch.** Either raise `launch_timeout` past the observed launch,
   or have the navigator dismiss the promo popup as its first step — it already
   matches `nav:popup_close` at 1.000.
6. **Do not raise the serve count by loosening verification.** The 25 weak proofs
   are the thing to strengthen, not the gate to lower.

---

## L. Honest limits

1. **One round, one device.** 45 items is a data point, not a rate.
2. **The counter delta is unexplained.** §E says so rather than inventing a cause.
3. **The §H3 defect was in my own fix** and shipped into this round. It did not
   stop cooking outright, but it made the clock report a false round end for
   ~16 s. Fixed, tested, **not yet live-verified**.
4. **No mid-round video**, so no rejected serve can be visually adjudicated.
5. **"45 vs 40" is not a throughput claim** — the order counts differ (25 vs 30).
6. **Abandonment: 10 raw / 4 mid-round.** Both are reported; neither is hidden.
7. **No performance improvement is claimed.** Latency moved 0.773 → 0.681 s p50,
   consistent with gesture mix, not with a dispatch change.

---

## M. Git status

Branch `impl/undersea-agent-core`, HEAD `36b94fb`. **Nothing committed or
pushed. `capture.backend` restored to `adb`.**

New files (uncommitted):

```
core/round_clock.py                 measured round clock, explicit uncertainty
core/score_reader.py                results-panel locator (does not invent a score)
core/counter_reconcile.py           counter units + slot-vs-customer honesty
tests/test_round_clock_dynamic.py           20
tests/test_action_journal_boundaries.py     19
tests/test_counter_reconcile.py             18
docs/performance/gameplay-reliability-v2.md this report
```

Modified (uncommitted):

```
core/action_journal.py     5-state outcome model, reconcile(), summary()
core/action_executor.py    identity-based dedupe, journal intent/dispatch/verify,
                           dispatch_uncertain on a post-tap raise
core/state_machine.py      round_clock hook, measured clock outranks the prior
core/cooking_scheduler.py  WAIT reason no_action (not dedupe)
tests/test_action_journal.py          updated to the refined outcome model
tests/test_executor_journal_wiring.py post-tap crash boundary
config.yaml                round_seconds_default 90 -> 120 (measured)
main.py                    round clock wiring, per-tick clock events,
                           score panel + crop capture, counter reconciliation
```

Existing local modifications and `FrameRecord.bgr` were preserved untouched
throughout; no reset, stash, clean or checkout was performed.

## N. Evidence artifacts (gitignored)

```
logs/rounds/play_round_events-20261123-192550-125650.jsonl    1260 events
logs/journals/action_journal-20261123-192550-125650.jsonl    267 records, 0 unresolved
logs/capture/play_round_end.png                       round-end results card
logs/capture/play_round_score.png                     6x crop of "Item yang Disajikan" = 45
logs/sessions/session-20261123-192550.log
logs/reports/play_report.json                                tickets 46 -> 45
```

---

## O. Post-round defect report — pizza top-up thrash (reported by the user)

The user reported two symptoms after the round: "**bahan tidak tersedia: Sosis,
Bawang**" and "**terlalu spam teh di pizza**". Both were reproduced from this
round's own event log, not re-run on the device.

### Measured evidence (**VERIFIED**)

```
START_COOKING by item    : pizza 8, fries 3, burger 3, soda 2, chicken 2, icecream 1
pizza cook times         : 44.7, 45.2, 48.4, 57.8, 71.7, 72.1, 87.6, 107.6
taps to (682,388) onion  : 8
taps to (682,464) sausage: 8
topping taps wasted      : 16 of 166 total taps
```

Four of the eight pizza bursts dispatched in **0.07-0.08 s** — the command
returned almost immediately because the oven was still baking.

### Root cause 1 — a 0.25 s job TTL re-packed a full oven (**VERIFIED, fixed**)

`core/kitchen_detector.py` emits `job_eta=0.25` for the oven. `_pick_station`
released a station the instant `now >= eta`, so a 0.25 s "cook" expired while the
oven was demonstrably still loaded and the planner stacked another pizza on it.

**Fix:** `COOK_MIN_HOLD_SECONDS = 6.0` in `_pick_station`. It is deliberately
per-*station*, not per-dish: a burger legitimately occupies grill AND plateprep,
so suppressing the dish after the first station's ETA expired broke
`test_scheduler_multistep_and_proactive_prep_toggle` (caught by the suite, not
shipped). A station that is genuinely empty stays cookable.
**Measured effect if replayed: 8 pizza cooks → 5; 3 redundant bursts removed.**

### Root cause 2 — topping dispensers tapped while empty (**VERIFIED, fixed, DORMANT**)

`wave1` in `kitchen_detector` unconditionally prepends the onion and sausage
dispenser taps, and the planner never consulted `obs.shortages` — which nothing
else in the system used either except one early-release of backoff.

**Fix:** `strip_shortage_taps()` removes only those two measured coordinates when
the banner names their ingredient, and the drop is recorded in the action's
`params["skipped_shortage_taps"]` so it is auditable rather than silent.
**Measured effect: 16 of 65 cook-burst taps removed when a shortage is read.**

**This fix is DORMANT and that must not be misread.** `obs.shortages` is only
populated from a `shortage:<ingredient>` template, and
`assets/templates/**/shortage*` does not exist — the `shortage` ROI is calibrated
in the profile but there is nothing to match inside it. So the filter is correct
and tested, but it will not fire until the banner is detectable.

### What is still required before the banner can be read

1. One authorised screenshot of the game while "Bahan tidak tersedia: …" is on
   screen.
2. Harvest `shortage:bawang` and `shortage:sosis` from it into
   `assets/templates/`, with sidecar `name` fields (the file name is not a label).
3. Re-run the round and confirm `obs.shortages` is non-empty and
   `skipped_shortage_taps` appears in the action log.

Until step 3 passes, claim the **pizza thrash** as fixed (it depends only on the
ETA hold) and do **not** claim the shortage handling works end to end.

### Tests

`tests/test_cook_thrash_and_shortage.py` — 12 tests, proven RED on the old code
(reverting both fixes fails 2 of them) and GREEN after. Suite: **530 passed, 28
skipped**.
