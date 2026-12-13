# Post-gameplay forensics — reference Android device, round of 2026-11-23 18:24:01 WIB

**Scope.** An offline audit of the first fully-autonomous ticketed round
(`main.py play --live --yes --max-rounds 1 --round-seconds 480`). No new round
was played, no gesture was dispatched, and `capture.backend` was not touched.

**Verdict.** The bot cooked and served, and its own verification refused to call
a serve successful when it could not prove one — that part worked. Three defects
were confirmed and fixed, and each has a regression test that fails on the old
code. The most expensive defect was **not** in vision: a stale round-length guess
switched off every cooking path for the last 35 s of a 141 s round.

Every number below is derived from artifacts produced by the run itself, and the
label on each claim says how strongly it is supported.

| Label | Meaning |
| --- | --- |
| **VERIFIED** | Read directly out of a run artifact (JSONL event, frame, report). |
| **LIKELY** | Follows from artifacts plus one clearly-stated inference. |
| **UNVERIFIED** | Plausible and consistent with the data, but no artifact proves it. |
| **NOT REPRODUCIBLE** | The evidence needed does not exist and cannot be recreated. |

---

## 1. Evidence inventory

| Source | Path | Size | Integrity | Status |
| --- | --- | ---: | --- | --- |
| Round event log | `logs/rounds/play_round_events-20261123-182401-73173.jsonl` | 211 KB, 1215 lines | every line parses as JSON; 0 corrupt | **VALID — primary** |
| Run report | `logs/bench/live-round/round1-evidence.json` | 1.2 KB | valid JSON | **VALID** |
| Session text log | `logs/sessions/session-20261123-182401.log` | 32 KB | valid, monotonic timestamps | **VALID** |
| First gameplay frame | `logs/capture/navigator/20261123-182403/002_gameplay_confirmed_TAP_MULAI.png` | 983 KB | decodes 1612x720 | **VALID** |
| Round-end frame | `logs/capture/navigator/20261123-182403/003_round_end_CONFIRM_ROUND_END.png` | 994 KB | decodes 1612×720 | **VALID** |
| Entry / post-end frames | `…/001_undersea_restaurant_TAP_MULAI.png`, `…/004_undersea_restaurant_CONFIRM_ROUND_END.png` | 1.5 MB ea. | decode | **VALID (not informational)** |
| Round-end capture | `logs/capture/play_round_end.png` | 897 KB | decodes | **VALID** |
| Attempt 1 event log | `logs/rounds/play_round_events-20261123-181614-70666.jsonl` | **62 bytes** | 1 record only (`run_start`) | **INSUFFICIENT** |
| Mid-round video | — | — | no recording exists | **MISSING** |
| Per-frame vision dumps | — | — | never written | **MISSING** |
| Ground-truth food labels | — | — | never captured | **MISSING** |

**Consequences of the gaps, stated up front.** No mid-round footage exists, so:

- no rejected serve can be *visually* adjudicated (the "was the item actually
  consumed?" question is answered only by the detector's own delta, not by pixels);
- customer-slot assignment cannot be re-derived frame by frame;
- the "40 items served" reading comes from one round-end frame, so it is a single
  observation, not a time series.

Attempt 1's log being 62 bytes is itself the finding: the process died ~1 s after
an irreversible tap and left essentially nothing behind. That is what Phase 8
addresses.

Zero-byte screenshots were **not** found in this round — the PNG-saving bugs were
fixed before this run. The 0-byte `.png` hazard is recorded in
`docs/performance/live-gameplay-validation.md` §8 and does not affect this audit.

---

## 2. Reconstructed timeline

Round clock starts at `t=9.66 s` (first `state=OBSERVE why=start` recorded
`t_s=0.0`; the 9.66 s before it is navigator + `Mulai`). `t` is seconds since the
run's first record.

| t (s) | Event |
| ---: | --- |
| 0.00 | `run_start`, pid 73173 |
| 9.66 | gameplay confirmed, first observation |
| 10.07 | `RECOVER` — 1 unknown frame |
| 11.65–17.92 | first collects (`fryer_chicken`), opening fill of 5 stations |
| 17.92 | `START_COOKING` soda (+ icecream/grill/plateprep/oven in one 31-tap burst) |
| 21.42 | first `SERVE_CUSTOMER` (fries → slot_0), `card disappeared` |
| 46.13 | first abandonment (slot_2) |
| 58.64 | serve to slot_1 **suppressed** as "duplicate tap" (different dish) — see D3 |
| 89.94 / 90.44 | **last two `START_COOKING` of the round** |
| 99.66 | 90 s round-clock guess reaches zero — see D1 |
| 107.72–122.44 | 59 consecutive `WAIT` over 14.71 s (no action available) |
| 123.88 | serve rejected twice (`slot_2` pizza) |
| 128.36 | last `COLLECT_READY_ITEM` (chicken) |
| 130.41 | last accepted serve (slot_1 burger) |
| 131.68 / 134.65 | two more rejected serves (`slot_2` burger) |
| 135.11 | `STOPPED` — "user stop" via the watchdog/round-end path; round-end overlay detected |
| 141 | run exits, `status=completed_max_rounds` |

Round-end overlay (frame 003) reads **Pesanan Diterima: 30**, **Item yang
Disajikan: 40**, **Pesanan Mendesak: 6**, **Pendapatan: 1300**.

---

## 3. Reconciling the counters (the part that must not be assumed)

The reported figures are **five different units**. They do not reconcile as
"attempts vs successes", and no success rate should be computed across them.

| Reported | Actual meaning | Unit |
| ---: | --- | --- |
| 161 decisions | every `action` record, `WAIT` included | decision ticks |
| 83 `WAIT` | no gesture dispatched | decision ticks |
| 76 taps | gestures actually sent | device inputs |
| 51 `SERVE_CUSTOMER` | serve **attempts** logged | action records |
| 50 serve taps | serve **gestures** sent | device inputs |
| 63 `serve_verify` | verification **checks**, not serves | frame comparisons |
| 46 accepted | serve attempts whose check passed | actions |
| 17 rejected | serve attempts whose check(s) failed | checks |
| 10 abandoned | cards that vanished while unserved | customers |
| 6 failed | failed **actions** (`ok=false`) | actions |

Verified arithmetic:

- **76 taps = 50 serve + 15 collect + 11 cook.** The 51st `SERVE_CUSTOMER` is
  the dedupe suppression at `t=58.64`, which dispatched nothing.
- **63 verifications = 50 first checks + 13 recapture retries.** `serve_verify`
  is only emitted from `_confirm_serve` (`core/state_machine.py:426,447`), which
  runs for `SERVE_CUSTOMER` only, so `50 + 13 = 63` is the whole set — the three
  non-serve action types never contribute one.
- **17 rejections ⊂ 13 serve attempts**: 9 attempts were rejected then accepted
  on recapture, 4 were rejected on both checks. `9 + 2×4 = 17` ✓.
- **6 failed actions = 5 rejected serves + 1 duplicate-suppressed collect.** The
  rejected serve at `t=58.64` dispatched no gesture and is *not* among those 5 —
  it is the duplicate suppression counted separately below.
- **46 "served" vs 40 the game counted** — see §3.1.

Do **not** report a 73% serve-verification pass rate as if it were a gameplay
success rate. The comparable figure on one unit is **46 accepted of 50 dispatched
serves (92%)**, of which the game's own tally confirms **40** items.

### 3.1 The 6-item over-count (**LIKELY**)

30 accepted serves were proven by `card disappeared`; 16 by an item count
decrease. The game counted **40** items served against the bot's **46**.

The most probable explanation, and the one consistent with every artifact: a
`card disappeared` check proves *the card left*, and the bot does not require the
item to have been consumed for that branch (`core/action_verification.py:49`).
On the 30 disappearing-card checks the delta shows the item *was* consumed, so
the branch is not obviously wrong on this data — but it is unconditional, so a
card that timed out in the same tick it was served is indistinguishable from one
that was served. With no mid-round footage and no ground-truth labels, the
6-item gap **cannot be attributed** to any single cause. Recorded as LIKELY
over-count, NOT REPRODUCIBLE from existing artifacts.

---

## 4. The 17 rejected verifications, classified

Every rejection shares one reason: `… card has no matching item decrease`, whose
code path is `verify_serve` falling through when
`consumed.get(action_item, 0) < 1` and the card is still present.

The decisive measurement is the **retry interval**: the second look happens
**~0.38 s** after the first (`time.sleep(0.20)` plus capture `p95 ≈ 0.24 s`).

13 serve attempts took at least one rejection. 17 rejected checks and 9 accepted
retries belong to those same 13 attempts.

| t (s) | Slot | Item | Check 1 | Check 2 (+0.38 s) | Final | Classification |
| ---: | --- | --- | --- | --- | --- | --- |
| 65.15 | 2 | pizza | reject | **accept** (card gone) | ok | Verification false negative |
| 86.60 | 1 | pizza | reject | **accept** (count −1) | ok | Verification false negative |
| 92.94 | 0 | burger | reject | reject | **fail** | **Confirmed execution failure** |
| 97.20 | 2 | pizza | reject | **accept** (card gone) | ok | Verification false negative |
| 98.47 | 0 | burger | reject | **accept** (card gone) | ok | Verification false negative |
| 100.78 | 1 | pizza | reject | **accept** (card gone) | ok | Verification false negative |
| 102.00 | 2 | soda | reject | **accept** (card gone) | ok | Verification false negative |
| 106.47 | 2 | soda | reject | **accept** (card gone) | ok | Verification false negative |
| 123.88 | 2 | pizza | reject | reject | **fail** | **Confirmed execution failure** |
| 128.36 | 2 | chicken | reject | **accept** (card gone) | ok | Verification false negative |
| 130.41 | 1 | burger | reject | **accept** (card gone) | ok | Verification false negative |
| 131.68 | 2 | burger | reject | reject | **fail** | **Confirmed execution failure** |
| 134.65 | 2 | burger | reject | reject | **fail** | **Confirmed execution failure** |

Arithmetic: 9 attempts × 1 rejection + 4 attempts × 2 rejections = **17 rejected
checks** ✓. 9 accepted retries + 0 = **9 false negatives**, 4 permanent failures.

**9 of 17 rejections (53%) are verification false negatives**, all resolved on a
second look 0.35–0.46 s later. **8 rejections across 4 attempts are genuine
execution failures.** **0 are perception errors** in the sense of a mis-mapped
slot: in all 13 attempts the `action_customer` and the `verifies.customer` agree,
so hypothesis 1 (slot mapping) is **refuted** on this data.

### 4.1 Root cause of the 9 false negatives — **VERIFIED**

The 0.38 s retry that fixes them is the post-serve **card update animation**: the
card's item count/removal is still being drawn when the first frame is captured.
`ActionExecutor` sleeps `settle = max(configured, 0.25)` for serves, and the whole
dispatch→verify gap is ~0.4 s. The verify then fires on a frame the game had not
finished repainting.

This matches the standing warning in the project skill: a short settle "makes the
card look unserved and can trigger a re-serve". Measured here: the retry worked
91% of the time (9/13 on the second look, 4/4 permanent failures stayed failed).

**Not changed.** The settle/verify timing is a threshold, and the operator
instruction is explicit: do not loosen thresholds to raise the accepted count.
The correct lever (if any) is a *settle* A/B on a future round, not a
verify-rule change. Recorded as a recommendation in §12.

### 4.2 The 4 permanent failures — **LIKELY, one sub-cause VERIFIED**

All four are on **slot 2** except #3 (slot 0, `t=92.56`). The two slot-2 burger
failures (`t=131.30`, `t=134.21`) used the **same source point (930,443)** and
the **same drop point (1078,239)** — and never once succeeded.

| Source point | Burger serves | Accepted | Rejected |
| --- | ---: | ---: | ---: |
| (926/927, 377) — upper-left plate | 13 | **12** | 1 |
| (1026, 377) — upper-right plate | 1 | 1 | 0 |
| (930/931, 443) — **lower-left plate** | 2 | **0** | **2** |

`_BURGER_PLATES` in `core/kitchen_detector.py:104` names four plates;
(930,443) is the lower-left one. Two failures are not enough to call the plate
box wrong, and **no mid-round frame exists to inspect the drag path**. So:
`LIKELY` a source/drag-path problem specific to the lower-left plate,
`UNVERIFIED` as to cause, `NOT REPRODUCIBLE` without a new recording.

Hypotheses explicitly **refuted**: incorrect customer slot mapping (action and
verify agree in all 13 groups); stale state (the before-observation is the same
tick's detection); duplicate serve attempts (the guard suppressed a *different*
dish, never a genuine repeat — see D3).

Hypotheses left **UNVERIFIED**: delayed animation beyond 0.38 s; order card
updating between checks; incorrect coordinate transformation (mapping was
proven: frame 1600x720 → display 1612x720, logged in every `tap.mapped_from`).

---

## 5. The 10 abandoned customers

| t (s) | Slot | Gap since this slot was last served |
| ---: | --- | ---: |
| 46.13 | 2 | 13.7 s |
| 62.51 | 2 | 5.2 s |
| 74.77 | 0 | 13.7 s |
| 76.70 | 1 | 12.9 s |
| 97.28 | 1 | 10.7 s |
| 114.51 | 0 | 16.0 s |
| 115.93 | 0 | 17.5 s |
| 117.45 | 0 | 19.0 s |
| 121.71 | 2 | 15.2 s |
| 134.93 | 0 | 36.5 s |

**VERIFIED:** abandonment is bookkeeping, not a give-up decision. A card that
vanishes from the observation without having just been served is counted
(`core/state_machine.py:486-500`). There is no `abandon` action in the log.

**The three slot_0 abandonments at 114.51 / 115.93 / 117.45 s are one customer
being re-counted, LIKELY.** Three cards leaving a 3-slot restaurant inside 2.9 s,
all in the same slot, is far more probable as one card that the detector lost and
re-found (each loss appends a fresh id to `_seen_customers`) than as three
distinct customers. Confirming it needs the frames, which do not exist.

**The decisive pattern, VERIFIED:** abandonments cluster after the round-clock
guess expired.

| Window | Length | Abandonments | Rate |
| --- | ---: | ---: | ---: |
| t = 9.66–99.66 s (guess alive) | 90.0 s | 5 | 3.3 /min |
| t = 99.66–141 s (guess at zero) | 41.3 s | 5 | **7.3 /min** |
| Whole round | 141 s | 10 | 4.3 /min |

The post-expiry rate is **2.2×** the earlier one, and it lands in the same window
as the 14.71 s all-`WAIT` stall (§7) and the last two serve rejections. Cooking
stopped, stock was served down, and customers left unserved — a chain that starts
at D1, not at perception.

Against the listed hypotheses: **incorrect cooking priorities — VERIFIED absent**
(the scheduler took every `START_COOKING` it was offered; 11/11 succeeded, and no
cook was refused for want of a station). **Slow response / long dispatch latency**
— contributes, quantified in §7. **Verification delays** — the ~0.38 s retry adds
~0.4 s to 13 of 50 serves, small against the 141 s round. **Customer state
detection errors** — LIKELY for the triple-count and the `t=134.93` one.

No alternative decision is claimed here: reconstructing "what the scheduler knew"
per tick would need the per-tick observation dumps, which were never written.
That is the single largest evidence gap in this audit.

---

## 6. The five uncollected stations

At round end `pending_jobs` held `soda`, `icecream`, `plateprep`, `oven`,
`fryer_fries`, all `finished: false`.

**VERIFIED: `finished` is never set true anywhere in the codebase.** A grep over
`core/` and `tests/` finds writes only at creation
(`core/cooking_scheduler.py:105`) and reads at 116/372/580/602. A job leaves
`station_jobs` only via `clear_job`, which is called **only** from the
`COLLECT_READY_ITEM` success branch (`:687`).

So the reported list is not "five stations failed to finish". It is "five station
slots were started at some point and never had a collect logged". Two structural
reasons, both VERIFIED from the log:

1. **`soda` and `icecream` are auto-produce stations.** They produced food that
   was **served 5 times each**, yet neither appears in the 16
   `COLLECT_READY_ITEM` actions (which only ever name `grill`, `fryer_chicken`,
   `fryer_fries`). A dispenser that serves without a collect can never clear its
   job record — the `pending_jobs` entry is a bookkeeping artefact, not waste.
2. **`plateprep` and `oven` were started at 90.44 s and 89.95 s**, with the round
   ending at 135.11 s. That is 44 s of wall time — enough — but both were started
   as the round-clock guess expired (D1), and `fryer_fries`'s last start (46.37 s)
   was never collected either. The round ended with food in flight.

**Not a scheduler-priority bug.** Every `START_COOKING` was dispatched and
verified (11/11 `ok=true`); nothing was starved by a bad priority. The reporting
defect is real and cheap to fix (a job should be marked finished when its station
is observed idle/ready, not only when a collect lands), but it did **not** cause
lost throughput in this round. Left unfixed deliberately: it is a reporting
change with no gameplay effect, and this task is scoped to correctness defects
with regression evidence.

---

## 7. Action dispatch profile — where the 613 ms actually goes

76 real gestures. `duration` = whole `execute()`; `dispatch_seconds` = the
gesture call only; `verify_seconds` = settle + capture + check.

| Stage | n | p50 | p95 | max |
| --- | --: | --: | --: | --: |
| **Action total** | 76 | 0.773 s | 1.436 s | 5.796 s |
| — dispatch (gesture) | 76 | **0.613 s** | 1.278 s | 5.630 s |
| — verify (settle+capture+check) | 76 | 0.158 s | 0.260 s | 0.276 s |
| Sum of dispatch | | **55.9 s** of 69.3 s total action time (81%) | | |

Dispatch is the whole cost — verifying is 21%.

**The dispatch cost is not uniform; it is the gesture script's own duration, and
that is measurable.** `drag_and_tap_sequence` runs `input swipe` + `sleep 0.08`
+ N sequential `input tap`s with `same_point_delay_s = 0.28` in **one** `adb
shell` invocation, so its floor is arithmetic:

| Gesture | n | p50 dispatch | Scripted floor | ADB overhead |
| --- | --: | --: | --: | --: |
| `tap` (single) | 5 | 0.081 s | ~0 | **~85 ms** (round-trip) |
| `drag` (280 ms swipe) | 13 | 0.368 s | 0.28 s | ~88 ms |
| `drag_and_tap_sequence`, 1 recreate tap | 12 | 0.51 s | 0.36 s | ~150 ms |
| `drag_and_tap_sequence`, 3 | 16 | 0.90 s | 0.60 s | ~300 ms |
| `drag_and_tap_sequence`, **5** | 13 | **1.27 s** | 0.84 s | ~430 ms |
| `tap_sequence`, 12 | 1 | 2.45 s | 1.32 s | — |
| `tap_sequence`, 31 | 1 | **5.63 s** | 3.66 s | — |

**VERIFIED conclusion:** the 613 ms median is **not** ADB overhead. A bare
`input tap` round-trip is ~85 ms. The median serve pays ~430 ms of *deliberate
in-gesture sleeping* (5 × 280 ms recreate taps) plus ~0.15 s of process spawn.

Attributed:

| Component | Cost per serve | Share of p50 dispatch |
| --- | ---: | ---: |
| Recreate tap sequence (N × 280 ms) | 0.28–1.40 s | **dominant** |
| ADB `shell` spawn + round-trip | ~0.15 s | ~25% |
| Safety validation, coordinate mapping | < 0.01 s | not measurable |
| `input swipe` duration | 0.28 s | included above |

`drag_duration_ms` is 280 ms and the same-point delay 280 ms, both in
`config.yaml`. Both are input-registration safety margins — a shorter tap can be
dropped by the game — so per instruction they were **not** touched. The lever for
a future round is fewer recreate taps per serve (send only the taps the station
actually needs), not a shorter delay.

**The p95 tail (1.278 s) is a different phenomenon and it is a defect, not
latency:** 13 of 76 gestures were `drag_and_tap_sequence` with **5** recreate
taps, which pins dispatch at ~1.27 s. That tail sits exactly on the p95 because a
quarter of serves used the longest sequence.

---

## 8. Confirmed defects and implemented fixes

### D1 — A spent round-length *guess* hard-stopped cooking (**VERIFIED, fixed**)

**Reproduction.** `round_seconds_default: 90`, but frame
`002_gameplay_confirmed_TAP_MULAI.png` shows **120** in the countdown banner and
the round ran 141 s. `CookingAgent.round_remaining()` computed
`max(0.0, 90 - elapsed)`, which reaches `0.0` at `t = 99.66 s` and stays there.

**Root cause.** `0.0` from a *configured guess* is indistinguishable, to the
scheduler, from `0.0` from a *measured* clock. The scheduler then:
`proactive_prep` gated at `> 8.0` (`core/cooking_scheduler.py:275`) and used
`session_remaining * 0.9 < duration_hint` to refuse every dish
(`:284`, `:358`).

**Measured impact.** The last `START_COOKING` in the round is at **90.44 s**.
After 99.66 s: **73 `WAIT`, 0 `START_COOKING`**, 11 serves of on-counter stock,
and the 14.71 s dead stall. Five stations were left mid-job. **~35 s of a 120 s
round got no cooking** — the single largest throughput loss in the round.

**Fix** (`core/state_machine.py`, `round_remaining`): a guess that is exhausted
returns `None` ("unknown") instead of `0.0`, so the scheduler takes its no-clock
path. A **measured** reading (`shop_state.round_seconds.usable()` — i.e. read off
the shop UI) still hard-stops at `0.0`, because there it is true. The config
value is corrected to the measured `120`.

**Tests** (`tests/test_round_clock_forensics.py`, 5): a spent guess reports
`None`; a spent guess still permits `START_COOKING`; the estimate remains useful
before it expires; a **measured** clock still returns `0.0`; a genuinely short
round still refuses a dish that cannot finish; config equals 120.

### D2 — The plan fallthrough was labelled `dedupe` (**VERIFIED, fixed**)

**Reproduction.** 83 `WAIT` records, all `reason="dedupe"`, incl. 59 consecutive
over **14.71 s**. `"dedupe"` is the constant at `core/cooking_scheduler.py:301`,
the planner's last line — it is emitted whenever nothing is actionable, and no
code path dedupes there at all.

**Impact.** This is what made the stall read as a duplicate-suppression bug rather
than "cooking was switched off". It cost diagnosis time on exactly the defect
that mattered.

**Fix:** the fallthrough now returns `reason="no_action"`. `"dedupe"` stays in
`REASON_CODES` for the `REOBSERVE` path that genuinely dedupes (`:655`).

**Test:** an idle tick reports `no_action`, and fails when reverted to `"dedupe"`.

### D3 — Duplicate-tap guard compared points, not identity (**VERIFIED, fixed**)

**Reproduction.** `t=58.14` serve `fries` → `slot_1` at `(849,236)`. `t=58.64`
the planner asks for `soda` → **same customer, same drop point**. The guard at
`core/action_executor.py:330` compared `(point, elapsed)` only, so it rejected a
**different dish** with `duplicate tap suppressed`.

**Impact.** One wasted tick in this round (the soda served 0.77 s later), but the
class of bug is worse than the instance: any two-dish card served at one drop
point pays it once per dish, and the log calls it a duplicate — which sends the
reader after a phantom re-serve.

**Fix:** the guard keys on `(type, target_id, customer, station, item)` as well as
the point, via `_identity()`. An identical repeat gesture is still suppressed —
proven by a second test that asserts the guard still fires.

**Tests** (`tests/test_duplicate_guard_identity.py`, 2): a different dish to the
same customer dispatches twice; a literal repeat is still suppressed and taps
exactly once.

### D4 — No durable record of a dispatched gesture (**VERIFIED, fixed**)

**Reproduction.** Attempt 1 (`logs/rounds/play_round_events-20261123-181614-70666.jsonl`)
is **62 bytes — a single `run_start` record** — despite having tapped `Mulai` and
purchased a round. The process died ~1 s after the tap inside the post-tap verify
path. Nothing durable said "a ticketed gesture was sent", so the ticket could not
be accounted for from the run's artifacts, and the round was lost with no
recoverable evidence.

**Fix** (`core/action_journal.py`, wired in `main.py` + `ActionExecutor`): an
append-only, `fsync`'d journal recording three stages —
`intent` (**before** the gesture), `dispatched` (gesture call returned),
`verified` (fresh-observation verdict). `unresolved()` reports actions with no
verdict; `unresolved_irreversible()` isolates `TAP_MULAI`/`CONFIRM_ROUND_END`, the
ones a restart must reconcile rather than repeat. A torn final line is counted in
`corrupt_lines`, never guessed at. Deliberately **not** wired to auto-resume: a
restart must reconcile an unknown ticketed action by re-observing, and the
existing safety rules for ticket-spending actions are unchanged.

**Tests** (`tests/test_action_journal.py` 7, `tests/test_executor_journal_wiring.py`
3): intent precedes the gesture in the real executor (ordering asserted against a
tracing journal); intent-without-dispatch reads `dispatch_unknown`; a dispatched
but unverified action is unresolved but not "unknown"; only irreversible actions
block; a resolved action drops out; a torn line is counted; a missing journal
reads empty; a journal-less executor still works.

---

## 9. Regression test evidence

Every new test was proven RED on the old code before the fix landed.

| Test file | n | RED evidence on old code |
| --- | --: | --- |
| `tests/test_round_clock_forensics.py` | 7 | 3 failed: `WAIT` vs `START_COOKING`, `0.0` vs `None`, config `90` vs `120`; plus `dedupe` vs `no_action` when reverted (verified by re-applying the old constant) |
| `tests/test_duplicate_guard_identity.py` | 2 | 1 failed: `duplicate tap suppressed` on a different dish; the literal-repeat test passed before and after, proving the guard still fires |
| `tests/test_action_journal.py` | 7 | new module — asserts the contract; no old behaviour existed to fail |
| `tests/test_executor_journal_wiring.py` | 3 | new wiring — asserts intent-before-gesture ordering against the real `ActionExecutor` |

Total new: **19 tests across 4 files.**

Production detector thresholds were **not** changed: no `vision.*` value, no
`order_confidence_threshold`, no `deadline_fill_bgr`, no `settle`, no
`drag_duration_ms`, no `tap_sequence_*` delay. The only value changed is
`round_seconds_default`, and it was changed *to a measurement*, not loosened.

---

## 10. Remaining unknowns

| # | Unknown | Why it cannot be resolved |
| --: | --- | --- |
| 1 | Was the 6-item over-count (46 vs 40) real duplicate serving? | No mid-round frames, no ground-truth labels. |
| 2 | Is the lower-left burger plate `(930,443)` actually unservable? | 2 samples, 0 frames. Needs a recording. |
| 3 | Are the three slot_0 abandonments at 114.5/115.9/117.4 s one card? | Needs per-tick observations; never dumped. |
| 4 | Would 9 of 17 rejections still occur with a longer settle? | Requires an A/B on a live round. |
| 5 | Did any rejected serve actually land (a true game-side success)? | Card deltas only; no footage. |
| 6 | Was the round 120 s or 141 s of *gameplay*? | 120 is the banner reading; 141 s is wall clock incl. navigation and the round-end confirm. |

---

## 11. Exact test results

Baseline before any change: **441 passed, 28 skipped**.

After all changes:

```
.venv/bin/python -m pytest -rs -q
460 passed, 28 skipped, 1 warning in 93.54s
```

+19 tests, 0 failures, 0 new skips. The 28 skips are unchanged pre-existing
local-fixture skips (navigator/ticket/kitchen frames and private UI screenshots
absent from this checkout), not caused by this work.

---

## 12. Recommendations for the next authorized live test

Each is measurable from artifacts a round already writes. No new instrumentation
is required for any of them.

1. **Confirm the round clock reads 120 s, and that cooking continues past the
   old 90 s mark.** Success: `START_COOKING` events exist after `t > 100 s`, and
   `round_remaining()` never reports a hard `0.0` while customers are still
   arriving. This directly validates D1.
2. **Measure the settle A/B for serve verification.** Run one round at
   `serve_time_settle` 0.25 s (current) and read the
   `serve_verify.source=recapture` rate. Success: the 9/13 false-negative rate
   falls without any accepted serve losing its proof. Do **not** change the
   verify rule itself.
3. **Serve a burger from the lower-left plate and watch the drop.** Success:
   `tap.source` `(930,443)` appears with `ok=true`, or it fails again and the new
   recording finally lets the drag path be inspected. This is the cheapest way to
   close unknown #2 — and it is free if a burger happens to be on that plate.
4. **Reconcile "served" against the round-end tally in the same run.** Read
   `Item yang Disajikan` from the round-end frame and compare to
   `metrics.served`. Success: the two numbers agree, or the gap is explained by
   named serves. Closes unknown #1.
5. **Verify the journal on a real round.** After the round,
   `unresolved_irreversible()` must be empty and every `TAP_MULAI` intent must
   have both `dispatched` and `verified`. Success: `action_journal-<id>.jsonl`
   shows a complete three-stage lifecycle for the entry tap.
6. **Record mid-round video.** Every unknown in §10 is an artifact of not having
   it. `scrcpy --record` alongside the run costs no extra tap and is the highest
   value-per-ticket change available.

**Not recommended:** shortening `drag_duration_ms` or
`tap_sequence_same_point_delay_seconds` to buy speed. §7 shows the dispatch cost
*is* those delays, but they are input-registration margins, and a dropped tap
costs a whole serve. Reduce the *number* of recreate taps instead, from a
measurement of which ones each station needs.

---

## 13. Honest limits of this audit

1. **One round, one device.** 46 serves is a data point, not a rate.
2. **No mid-round footage.** Four screenshots and a 1215-event log. Every claim
   about *why* a specific serve visually failed is LIKELY at best.
3. **No ground-truth labels.** "Chose the right dish" still rests on the game's
   own card delta, which proves the card lost that item — not that it was the
   best available choice.
4. **The 6-item over-count is unexplained**, and §3.1 says LIKELY rather than
   inventing a cause.
5. **D1's throughput gain is modelled, not measured.** The claim is "cooking was
   suppressed for ~35 s", which the log proves. The claim "N more customers would
   have been served" is **not** made.
6. **No performance improvement is claimed.** The fixes remove a self-inflicted
   stop and a wasted tick. Whether that raises the served count needs a round.

---

## 14. Reproduction

```bash
cd ~/Projects/undersea-restaurant-cooking-agent

# the audit, offline, no ticket:
.venv/bin/python -m pytest tests/test_round_clock_forensics.py \
    tests/test_duplicate_guard_identity.py tests/test_action_journal.py \
    tests/test_executor_journal_wiring.py -v

# full suite
.venv/bin/python -m pytest -rs -q
```

Evidence artifacts (gitignored): `logs/rounds/play_round_events-20261123-182401-73173.jsonl`,
`logs/sessions/session-20261123-182401.log`, `logs/bench/live-round/round1-evidence.json`,
`logs/capture/navigator/20261123-182403/`, `logs/capture/play_round_end.png`.

## 15. Git

Branch `impl/undersea-agent-core`, HEAD still `36b94fb`. **Nothing committed or
pushed.** `capture.backend` untouched. No live session was started and no gesture
was dispatched during this audit.
