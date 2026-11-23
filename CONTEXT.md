# CONTEXT.md — MLBB Undersea Restaurant Cooking Agent

Single source of truth for any agent or developer resuming work in this repo.
**Core rule:** no game mechanic, coordinate, recipe, or state is invented —
every number below comes from recorded frames, hardware measurements, or
verified live runs on the target device.

The November 23 device observations were recorded on the implementation
branch before PR #2 merged into `main`. See the reliability reports for the
limits of each measured revision.

---

## 1. Overview & Architecture

An autonomous Python agent for the **Undersea Restaurant** minigame (MLBB ×
SpongeBob "Friend Fest") over non-root ADB: screenshot-driven navigation from
closed app to gameplay, HUD ticket reading, OpenCV 6-station / 7-slot kitchen
perception, deterministic priority scheduling with interleaved multi-klik bursts
and immediate post-serve dish recreation, semantic serve verification, and
optional Codiv JEV arbitration for ambiguous tie-breaks.

CPU-only, no GPU, no root, no game file modification, no memory injection, no
network tampering.

```
mlbb-cooking-agent/
├── main.py                CLI: doctor | navigate | jev-check | play | run | calibrate | record | replay | forward
├── config.yaml            policy knobs only (safety defaults: dry_run=true, allow_ticket_spend=false)
├── AGENTS.md              hard engineering & safety rules
├── PROGRESS.md            GameNavigator live milestone log (2026-11-22)
├── core/                  27 modules (vision, kitchen, nav, scheduler, executor, JEV, orchestrator)
├── assets/
│   ├── profiles/          itel_p661n_1612x720.yaml (calibrated ROIs, drop targets, forbidden zones), default.yaml
│   ├── recipes/           6 validated recipes (burger, chicken, fries, icecream, pizza, soda) + example_burger.yaml (unvalidated)
│   ├── templates/         8 top-level (button_mulai + 7 order_*), 9 nav/*, 11 hud_digits/*, 2 digits/*
│   └── reference/         ground-truth frames incl. frame_kitchen_empty.png
├── tools/                 18 capture / harvest / replay / analysis scripts
├── tests/                 pytest suite incl. real-frame regressions
├── docs/wiki/             16 topic pages
├── docs/state_evidence_fryer.md       raw fryer occupancy proof
├── docs/state_evidence_products.md    post-collection product sprite analysis
├── docs/superpowers/specs/            design specs
└── logs/                  runs, recordings, screenshots, videos (gitignored)
```

### Local Environment (measured)

| Item       | Value                                                                                                                              |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| OS         | Arch Linux + Hyprland                                                                                                              |
| Python     | **3.14.10** in `.venv` — always invoke `.venv/bin/python`                                                                          |
| Packages   | opencv-python-headless 5.1.0, numpy 2.5.5, PyYAML, pytest, requests                                                                |
| ADB        | 1.0.41 (platform-tools 37.x)                                                                                                       |
| ffmpeg     | n9.0.2 (`-vsync` removed → use `--fps`, never `--every`)                                                                           |
| CPU / RAM  | Intel i5-6200U, 4 cores, 7.2 GiB                                                                                                   |
| Test suite | **328 passed, 1 skipped** offline (`tests/test_record_pipeline.py:86` skipped when ADB disconnected; 0 skips when device attached) |

---

## 2. Device & Measured Hardware Timings

**itel P661N**, Android 13 (non-root `uid=2000 shell`), serial
`10608373C6104128`, model `itel_P661N`.

| Measurement                                          | Verified Value / Fact                                                                                                                                                                                                                                                                                                                                                                                           |
| ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Runtime resolution                                   | **1612×720 landscape** (`wm size` reports `720×1612` portrait — always use `img.shape`)                                                                                                                                                                                                                                                                                                                         |
| Package / Activity                                   | `com.mobile.legends` / `com.moba.unityplugin.MobaGameUnityActivity`                                                                                                                                                                                                                                                                                                                                             |
| PNG screencap (`adb exec-out screencap -p`)          | **849–997 ms** per frame                                                                                                                                                                                                                                                                                                                                                                                        |
| Raw screencap (`adb exec-out screencap`)             | **487–574 ms** (16-byte Android 12/13+ header `[w, h, fmt, cs]`) + host fast PNG (`IMWRITE_PNG_COMPRESSION=1`) ~25–70 ms; enabled via `capture.raw_screencap: true` with auto-fallback                                                                                                                                                                                                                          |
| Vision detect (`OrderDetector.detect`)               | **~135 ms** per 1612×720 frame; host `decode_png` **~38 ms**                                                                                                                                                                                                                                                                                                                                                    |
| Single `input tap` inside `adb shell`                | **~65–75 ms**                                                                                                                                                                                                                                                                                                                                                                                                   |
| Same-button game spawn cooldown                      | **201–404 ms** → handled via `tap_sequence_same_point_delay_seconds: 0.28` (`<= 30 px`) vs cross-button `tap_sequence_delay_seconds: 0.12`                                                                                                                                                                                                                                                                      |
| Pizza dough respawn time                             | **0.15–0.20 s** (`demo-manual-20261122.mp4`, `t=52.75s→52.95s→53.10s`)                                                                                                                                                                                                                                                                                                                                          |
| Human serve drag duration                            | **min 234 ms, median 402 ms** across 36 real drags → `drag_duration_ms: 280`                                                                                                                                                                                                                                                                                                                                    |
| Multi-touch constraint                               | Non-root Android 13 ADB `input` is strictly single-pointer (`/dev/input/event*` is `root:input` + SELinux). Parallel speedup is achieved via interleaved single-shell multi-klik bursts                                                                                                                                                                                                                         |
| Fast offline recording                               | `scrcpy` record-only reaches **29.83 fps @ 1600×720** (device drops off ADB after scrcpy restarts server → re-plug or `adb reconnect`)                                                                                                                                                                                                                                                                          |
| Vision, measured this run (2026-11-23)               | `detect()` p50 **110–113 ms** on 5 real frames after memoization (was 118–130 ms); see `docs/performance/scrcpy-benchmark.md`                                                                                                                                                                                                                                                                                   |
| scrcpy capture provider                              | **Real-device measured 2026-11-23.** c2d p50 163 ms / p95 244 ms vs adb_raw 874/1001 ms (5 runs each, alternating). Costs 173% CPU of one core vs 37%, and vision is 37% slower in wall-clock. **The device streams 1600x720, not 1612x720** (MediaCodec aligns width to 16); the provider reads geometry from ffmpeg and declares `display_size` for mapping. See `docs/performance/real-device-validation.md` |
| CPU / memory during scrcpy decode (host, sim source) | **137%** of one core across python+ffmpeg, peak RSS **84 MB**                                                                                                                                                                                                                                                                                                                                                   |

---

## 3. Calibrated Vision, Stations & Recipes

### 3.1 Orders, Deadlines & Drop Targets (`assets/profiles/itel_p661n_1612x720.yaml`)

- **Six dishes**
  (`assets/recipes/{burger,chicken,fries,icecream,pizza,soda}.yaml`, all
  `validated: true`, `duration_hint: 1.7`; `example_burger.yaml` remains
  `validated: false`): `burger`, `soda`, `pizza` (in-game **"Piza"**),
  `icecream` (**"Es Krim"**), `fries` (**"Kentang Goreng"**), `chicken` (**"Ayam
  Goreng"**).
- **Order cards** span 2 columns × max 2 rows (`dx > card_width` with y-band);
  `canonical_item()` strips `_row2` before alias lookup.
- **Deadline meters** (vertical green bar `BGR (30, 208, 79)`, fraction `0..1`,
  not seconds): `slot_0 (673, 110, 11, 169)`, `slot_1 (921, 110, 11, 169)`,
  `slot_2 (1162, 110, 11, 169)`.
- **Serve drag drop targets** (36/36 real drags in `demo-manual-20261122.mp4`):
  `slot_0 (590, 230)`, `slot_1 (840, 225)`, `slot_2 (1068, 228)`.
- **Forbidden top-up `'+'` zones** (hard-blocked by `SafetyGuard`): coins
  `(1165, 17, 34, 33)`, cash `(1303, 16, 33, 34)`, ticket `(1445, 16, 34, 33)`.

### 3.2 Six-Station / Seven-Slot Kitchen (`core/kitchen_detector.py`)

Calibrated at `1612×720` against
`assets/reference/real_session/frame_kitchen_empty.png` (scales proportionally
to any landscape frame).

- **`in_kitchen` gate:** median mean-abs-diff across 3 static landmarks `< 16.0`
  AND left fryer oil red mean `>= 215.0`.
- **Green progress dial detector:** HSV `H∈[45,78], S>=140, V>=120`, threshold
  `>= 35 px`.

| Station ID      | Capacity / Geometry                       | Action Coordinates (1612×720) & Rules                                                                                                                                                                                       |
| --------------- | ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `soda`          | 3 cups + 3 dials                          | Tap `(280, 310)` × empty cups (`diff>=25.0` ready)                                                                                                                                                                          |
| `icecream`      | 3 cones + 3 dials                         | Tap `(225, 450)` × empty cones (`diff>=25.0` ready)                                                                                                                                                                         |
| `fryer_chicken` | L basket (`oil_g < 182.5`) + 2 plates     | Ready: lift `(408, 550)` → reload `(412, 652)`; Idle: `(412, 652)`                                                                                                                                                          |
| `fryer_fries`   | R basket (`oil_g < 190.0`) + 2 cartons    | Ready: lift `(495, 550)` → reload `(492, 658)`; Idle: `(492, 658)`                                                                                                                                                          |
| `oven`          | 2 dough prep slots + **3 baking shelves** | Alternating onion `(682, 388)` → sausage `(682, 464)` (`saus_px >= 850` separates onion rim `574` from sausage `1047–1186`) → load doughs `(805, 385)` / `(805, 462)`; fills all 3 shelves (`empty_shelves=3` emits 9 taps) |
| `grill`         | 4 grates + 4 dials                        | Raw patty tap `(1305, 565)`; lifts cooked patties onto waiting buns and reloads empty grates                                                                                                                                |
| `plateprep`     | 4 burger plates                           | `4×` bun `(1115, 570)` + alternating `4×` lettuce `(1140, 390)` ↔ tomato `(1140, 452)`                                                                                                                                      |

- **`recreate_sequences`:** emitted per dish (`soda`, `icecream`, `chicken`,
  `fries`, `pizza`, `burger`) on `KitchenSnapshot` / `GameObservation` (not
  forwarded to JEV prompts) for immediate post-serve replenishment.
- **Deliberate legacy contracts preserved:** `core/fryer_state.py` never emits
  `cooking`/`ready` (`FILL_DELTA=5.5`, `idle`/`occupied` only, see
  `docs/state_evidence_fryer.md`); `core/countdown.py` remains unwired.

---

## 4. Navigation, HUD Ticket Guard & Orchestration

### 4.1 `core/game_navigator.py`

Screenshot-driven state machine
(`APP_CLOSED → APP_LAUNCHING → LOBBY → EVENT_MENU / UNDERSEA_RESTAURANT → GAMEPLAY_CONFIRMED`,
plus `INVITE_POPUP` and `ROUND_END`), strictly fail-closed on unknown screens.

- **Lobby settle:** waits `lobby_settle_seconds: 5.0` so delayed login/promo
  popups appear before tapping Event.
- **Dual popup closing:** handles both circular X (`nav:popup_close`) and white
  promo X (`nav:popup_close_promo`) plus dimmed-overlay brightness heuristic
  (because CCOEFF `nav:event` stays `0.999` through a dimmed popup).
- **Friend invite & round end:** declines friend invites (`nav:invite_decline`)
  and confirms the post-round `Tagihan` screen (`nav:round_confirm`).
- **Dual gameplay clock:** detects gameplay via either white
  `nav:gameplay_clock` or pink `nav:gameplay_clock_pink` (`>= 0.85`).
- **Ticket spend gate:** `navigator.allow_ticket_spend: false` by default;
  tapping `button:mulai` requires explicit caller opt-in.

### 4.2 `core/ticket_guard.py`

- `read_ticket_from_image()` reads multi-digit ticket balance from top-right HUD
  (`HUD_ICON_SEARCH (1320,0,90,70)`, `HUD_DIGITS_BOX (1378,20,67,26)`), gated by
  `ticket_icon` (`HUD_ICON_THRESHOLD=0.85`, `HUD_ICON_MIN_BRIGHTNESS=75.0`) and
  digit correlation (`HUD_DIGIT_THRESHOLD=0.70`) against
  `assets/templates/hud_digits/*`.
- **Touching-digit sub-split:** oversized digit-height components (`cw > max_w`)
  are re-thresholded at `(195, 205, 215)` so bright ocean glare bridging two
  digits (e.g. `"44"`, 1 px bridge at gray `184`) splits cleanly
  (`[0.913, 0.945]`) without relaxing any fail-closed gate.
- `kill_enabled=False` by policy: `force_stop()` refuses and logs instead of
  killing the game (force-stopping still burns a ticket).

### 4.3 `core/session_orchestrator.py`

Runs
`navigate (no spend) → read HUD ticket balance → safety gates (dry_run / tickets > 0 / validated_recipes > 0) → tap Mulai → gameplay round → confirm Tagihan → repeat`
via `main.py play`.

---

## 5. Scheduling, Execution & Hybrid Codiv JEV

### 5.1 Priority Scheduler (`core/cooking_scheduler.py`)

1. **Collect ready (`COLLECT_READY_ITEM`):** when 2+ stations (`fryer_chicken`,
   `fryer_fries`, `grill`) are `ready`, `_collect_ready_action()` batches all
   collects first, then round-robin interleaved reloads in one shell burst.
2. **Serve ready (`SERVE_CUSTOMER`):** picks matching customer with lowest
   deadline; verifies serve semantically via customer order-card deltas
   (`core/action_verification.py`). Sets `skip_recreate=True` when
   `session_remaining < 4.0`.
3. **Opening multi-klik burst (`opening_prep: true`):**
   `_interleave_opening_burst()` combines all 7 opening stations
   (`soda×3, icecream×3, grill×4, bun×4, lettuce×4, tomato×4, fryer_chicken×1, fryer_fries×1, 3 pizzas`)
   into **ONE 33-tap burst** with zero consecutive same-button taps (`>30 px`
   apart) and a ~2 s natural gap before pizza #3. Yields if any customer has
   `deadline_fill <= 0.35`.
4. **Deadline rescue / idle station / proactive prep:** cooks missing dishes and
   tops up partially empty stations (`proactive_prep: true`).

### 5.2 Execution & Latency (`core/action_executor.py`, `core/adb_controller.py`, `core/state_machine.py`)

- **Immediate `recreate_on_serve`
  (`config.yaml: runtime.recreate_on_serve: true`, code default `False`):**
  executes `adb.drag_and_tap_sequence()` — serve drag + `80 ms` pause + dish
  recreate taps in ONE `adb shell` invocation — after validating every single
  tap coordinate through `SafetyGuard.check_point()`. Post-serve settle drops to
  `action_settle_seconds: 0.15` when combined.
- **Observation prefetch cache (`core/state_machine.py`):** caches
  `_prefetched_observation` alongside `_prefetched_frame` after
  `_confirm_serve()`, eliminating duplicate ~135 ms `OrderDetector.detect()`
  calls on consecutive ticks.
- **Current tuned `config.yaml` knobs:** `tick_seconds: 0.02`,
  `action_settle_seconds: 0.15`, `drag_duration_ms: 280`,
  `tap_sequence_delay_seconds: 0.12`,
  `tap_sequence_same_point_delay_seconds: 0.28`, `recreate_on_serve: true`,
  `capture.raw_screencap: true`, `scheduling.opening_prep: true`.

### 5.3 Hybrid Codiv JEV (`core/jev_client.py`, `core/decision_engine.py`)

- **Providers (`config.yaml`):** `codiv` (`openjev-latest`,
  `https://api.codiv.ai/v1/systemone`) and `codiv-visual` (`diffusiongemma-26b`,
  `https://api.codiv.ai/v1/chat/completions`), authenticated via `CODIV_API_KEY`
  in `.env` (gitignored). Local guard: `max_requests_per_minute: 60`,
  `min_seconds_between_requests: 0.5`, `cache_ttl_seconds: 6.0`.
- **Smart skip in `DecisionEngine`:** skips JEV on `anticipate`, `opening_prep`,
  and `choose_serve_target` whenever all matching customers have reliable
  deadlines (`conf >= 0.5`) with clear urgency margin
  (`fills[1] - fills[0] > 0.08`). Consults JEV only on ties (`<= 0.08`),
  unreadable deadlines, or ambiguous station picks.

---

## 6. Verified Live E2E Benchmarks (90 s Rounds on itel P661N)

All runs executed via `main.py play --live --yes --max-rounds 1` with user
approval on `10608373C6104128` (tickets progressed `47 → 43`):

| Trial  | Configuration / Milestones                                                                                                            | Rank        | Pesanan | Item | Tergesa | Pendapatan | Verified Serves & Notes                                                                                                                                                                                                                                                                               |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------- | ----------- | ------- | ---- | ------- | ---------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **#1** | Initial live cooking pipeline                                                                                                         | `TOP 54.7%` | 7       | 7    | 3       | 153        | `8/16` JEV fallbacks (old low RPM cap)                                                                                                                                                                                                                                                                |
| **#2** | Codiv RPM fix (`60 RPM`)                                                                                                              | `TOP 47.9%` | 8       | 8    | 2       | 221        | `8/8` JEV ok, `0` fallbacks; tickets `46 → 45`                                                                                                                                                                                                                                                        |
| **#3** | Same-button `0.28s` cooldown, pizza alternating, burger `4×`, opening full-fill                                                       | `TOP 31.8%` | 15      | 16   | 3       | 436        | `5/5` JEV ok, `0` fallbacks; **17** verified serves (`4 burger, 4 pizza, 3 soda, 3 fries, 2 icecream, 1 chicken`); tickets `45 → 44`                                                                                                                                                                  |
| **#4** | **33-tap interleaved multi-klik**, multi-collect, **3-pizza oven**, HUD `"44"` split                                                  | `TOP 33.5%` | 14      | 17   | 2       | 407        | `6/6` JEV ok, `0` fallbacks; `1` `n=33` opening burst in `7.655 s`, `n=12` & `n=4` multi-collects, 3rd oven shelf `[754, 666]` serve + `n=9` refill proven; **18** verified serves (`6 soda, 4 burger, 3 pizza, 3 fries, 2 icecream`); `0` single taps; tickets `44 → 43`; unlocked `"Pemilik"` popup |
| **#5** | **NOT YET RUN:** `recreate_on_serve` + `raw_screencap` + JEV clear-deadline skip + obs cache + `tick=0.02 / settle=0.15 / drag=280ms` | —           | —       | —    | —       | —          | Pending ADB reconnect + dismissing `"Pemilik"` popup on phone (`43` tickets)                                                                                                                                                                                                                          |

---

## 7. Hard Safety Constraints (Policy)

1. **`runtime.dry_run: true`** and **`navigator.allow_ticket_spend: false`**
   stay default in `config.yaml`. Never enable `--live` without explicit user
   consent in the current session.
2. **Never force-close MLBB** (`kill_enabled=False` in `TicketGuard`).
3. **Never tap purchase / top-up / diamond / confirm payment UI.** `SafetyGuard`
   and `forbidden` boxes in `itel_p661n_1612x720.yaml` stay enforced on every
   tap and tap sequence (including `recreate_on_serve`).
4. **Ask before spending any ticket.**
5. **Never push to `main` or merge PRs without authorization.** Use a feature branch.
6. **Never read, print, or commit secrets or local artefacts:** `.env`,
   `.env.*`, `logs/`, `SESSION.md`, videos.

---

## 8. Recurring Pitfalls (Do Not Re-Introduce)

1. Always call `.venv/bin/python`; system `python` lacks `numpy`.
2. Take resolution from `img.shape`, never `wm size`.
3. Template file names are not labels — only sidecar JSON `name` fields with
   semantic prefixes (`order:`, `station:`, `product:`, `nav:`, `button:`)
   count.
4. `detect_any(names=...)` must match exact names; multiscale dedupe uses centre
   distance `<= 0.45 × min(w, h)`, not IoU.
5. Card→icon mapping uses `dx > card_width` with y-band; `canonical_item()`
   strips `_row2` before alias lookup.
6. `core/screen_capture.py` must never import `order_detector` (import cycle).
7. `nav:event` stays `0.999` behind dimmed popups (CCOEFF is
   brightness-invariant) → keep popup-X + clock + dim-patch order in
   `GameNavigator.observe()`.
8. Same-button taps faster than `~200 ms` are dropped by the game (`0.28 s`
   delay or cross-button interleaving is required).
9. `ffmpeg` n9 removed `-vsync` → use `--fps`, not `--every`; keep
   `-movflags +faststart -flush_packets 1` when recording MP4s.
10. `pkill -f <pattern>` can match its own invoking shell.
11. `EntryGate` returns `entry_confirmed` in dry-run without tapping
    (`detail="dry run: no input sent"`). This is deliberate — verify gameplay
    from frames.

---

## 9. Next Immediate Step

1. Reconnect itel P661N (`10608373C6104128`) via USB and confirm `adb devices`
   shows `device` state + dismiss the `"Selamat! Kamu mendapatkan Pemilik"`
   popup if still visible.
2. Run `.venv/bin/python main.py doctor` and
   `.venv/bin/python main.py play --dry-run` to verify raw screencap and HUD
   ticket balance (`43`) live on hardware.
3. With user approval (spends 1 ticket), run **Live Trial #5**:
   `.venv/bin/python main.py play --live --yes --max-rounds 1` to benchmark
   `recreate_on_serve` + `raw_screencap` + JEV skip + obs cache and inspect
   `logs/session-*.log` + `logs/actions-*.jsonl` for remaining bottlenecks
   toward `90%+` order completion (minimal fleeing customers).

---

## 10. Quick Commands

```bash
cd ~/Projects/mlbb-cooking-agent

# Full test suite (always verify before committing)
.venv/bin/python -m pytest -rs -q

# Environment, ADB, templates & recipes check
.venv/bin/python main.py doctor

# Check Codiv JEV config / live read-only ping
.venv/bin/python main.py jev-check --ping

# Safe read-only dry-run (0 taps, 0 tickets)
.venv/bin/python main.py play --dry-run

# Live single round (ONLY with explicit user consent — spends 1 ticket)
.venv/bin/python main.py play --live --yes --max-rounds 1

# Offline replay / audits (no device, no ticket)
.venv/bin/python tools/replay_session.py logs/recordings/rec-20261122-132141
.venv/bin/python tools/harvest_stations.py logs/recordings/rec-20261122-124750
.venv/bin/python tools/harvest_products.py logs/recordings/rec-20261122-132141

# Performance: host pipeline on stored frames (no device), then live providers
.venv/bin/python tools/benchmark_capture.py --frames assets/fixtures/real --iterations 3
.venv/bin/python tools/benchmark_capture.py --compare-providers --duration 30
.venv/bin/python tools/benchmark_capture.py --provider scrcpy --duration 60
```

## 11. Documentation Index

- `AGENTS.md` — rules, safety policy, perception & git conventions
- `PROGRESS.md` — GameNavigator live verification report (2026-11-22)
- `docs/performance/scrcpy-benchmark.md` — host-side pipeline, latency
  definitions, measured vs NOT MEASURED
- `docs/performance/real-device-validation.md` — **real itel P661N validation**:
  5+5 alternating runs, the 1600x720 geometry finding, capture GO / gameplay
  unverified
- `docs/performance/live-gameplay-validation.md` — **first real round played**:
  1 ticket (47→46), 46 customers served, 73% serve-verify pass, 4 bugs the
  device exposed
- `docs/state_evidence_fryer.md` — fryer occupancy raw evidence (10/10
  transitions)
- `docs/state_evidence_products.md` — finished-dish sprite post-collection
  analysis
- `docs/superpowers/specs/2026-11-22-tahap1-hybrid-jev-navigation-design.md` —
  Tahap 1 hybrid JEV & navigation spec
- `docs/wiki/01-device-and-adb.md` … `docs/wiki/16-offline-ui-calibration.md` —
  topic guides


## Reliability and interrupted actions

The live CLI scans prior action journals in `logging.dir`. An unresolved
Mulai or round-end confirmation, or malformed journal history, blocks live
input. A fresh observation is required before an operator can reconcile a
record. Intent alone remains uncertain. Dry-run remains available for
observation. Keep the original journal and report a malformed file for review.

Serve card changes are intermediate evidence. A matching count decrease is
probable. Card disappearance and unchanged counts without independent proof
remain unknown. The game results panel supplies a separate round total.
