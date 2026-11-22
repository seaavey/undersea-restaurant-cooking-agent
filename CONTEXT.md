# CONTEXT.md — MLBB Undersea Restaurant Cooking Agent

Working context for any agent or developer who picks this project up. Read this
first. It states what is **proven**, what is **assumed**, and what is still
**unknown** — because the project's core rule is that no game mechanic is
invented.

Everything below is traceable to a file in this repo. Where a claim has no
evidence, it is marked `UNVERIFIED` or `UNKNOWN` on purpose.

---

## 1. What this project is

A Python agent that plays the **Undersea Restaurant** minigame in Mobile Legends
× SpongeBob ("Friend Fest") through ADB: detect the screen, read customers and
orders, cook at stations, serve, and keep order under time pressure. Detection
is state-based (OpenCV on real screenshots), never a static coordinate macro.

Modular, CPU-only, no GPU, no root, no game-file modification, no memory
injection, no network manipulation of the game.

```
mlbb-cooking-agent/
├── main.py                 # CLI: doctor | record | run | calibrate | replay
├── config.yaml             # policy knobs (no game coordinates here)
├── requirements.txt
├── core/                   # all logic
├── assets/
│   ├── templates/          # harvested CV templates + sidecar JSON
│   ├── profiles/           # layout profiles (measured coordinates)
│   ├── recipes/            # cooking recipes (validated: false until proven)
│   └── reference/          # curated screenshots used as ground truth
├── tools/                  # capture / record / replay / analysis scripts
├── tests/                  # pytest suite (incl. real-frame regression tests)
├── docs/wiki/              # detailed notes, one topic per page
└── logs/                   # runs, captures, analysis output (not source)
```

### Environment (measured)

| Item       | Value                                                               |
| ---------- | ------------------------------------------------------------------- |
| OS         | Arch Linux + Hyprland                                               |
| Python     | 3.14.9 in project `.venv`                                           |
| Packages   | opencv-python-headless 5.1.0, numpy 2.5.5, PyYAML, pytest, requests |
| ADB        | 37.0.0p1                                                            |
| ffmpeg     | n9.0.2 (both `ffmpeg` and `ffprobe` present)                        |
| CPU / RAM  | Intel i5-6200U, 4 cores, 7.2 GiB                                    |
| scrcpy     | installed (preview only; capture path uses ADB)                     |
| Test suite | `64 passed, 1 skipped` (`pytest tests/ -q`)                         |

---

## 2. Device facts (verified on hardware)

Device: **itel P661N**, Android 13, serial `10608373C6104128`.

| Fact                                                                                                                          | Evidence                                                                       |
| ----------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| `wm size` reports **720x1612** portrait, but MLBB renders landscape and `adb exec-out screencap -p` returns **1612x720 RGBA** | measured on every capture                                                      |
| `screencap` yields RGBA PNG, decoded to BGR                                                                                   | `core/screen_capture.py`                                                       |
| Screencap latency 0.4–1.3 s → practical capture rate **~1.3 fps**                                                             | `logs/capture/rec_long.log`: "101 frames in 73.8s (real 1.3 fps)"              |
| Game package / activity                                                                                                       | `com.mobile.legends` / `com.moba.unityplugin.MobaGameUnityActivity`            |
| Orientation flips to portrait (`mCurrentOrientation=0`) on launcher / notification shade — landscape is `1`                   | `adb shell dumpsys display`                                                    |
| Launch without touching the game                                                                                              | `adb shell monkey -p com.mobile.legends -c android.intent.category.LAUNCHER 1` |

**Rule:** always take resolution from the decoded PNG (`img.shape`), never from
`wm size`. Position math on the wrong assumption silently breaks every ROI.

---

## 3. What has been proven (with real frames)

### 3.1 The lobby "Mulai" button

- Box `(1257, 602, 276, 92)` in 1612x720.
- Template `assets/templates/button_mulai.png`, sidecar name `button:mulai`,
  threshold 0.85. Match scores observed: **1.00, 0.953, 0.932, 0.876**.
- Tapping its centre enters the session; the button disappears afterwards.
- Ticket counter sits right of a ticket icon on the same button; digit read with
  **confidence 0.862–0.944** (`count=1`). Method: HSV mask of dark orange-brown
  glyph pixels, connected components, digit identified by binary mask grid
  (32x48) against `assets/templates/digits/*`.

### 3.2 Order cards

Tall cream cards to the **right of each customer**, not small bubbles.

| Card (frame 006) | Region                  | Icon match                          | Number                   |
| ---------------- | ----------------------- | ----------------------------------- | ------------------------ |
| left             | x 900..1010, y 75..330  | pizza @ (931,168,58,40) conf 0.858  | 55, header "Tergesa 10%" |
| right            | x 1150..1250, y 90..330 | pizza @ (1175,168,58,40) conf 0.865 | 50                       |

### 3.3 Deadline meter (per card)

Vertical meter on each card's **left edge**.

| Property                       | Measured value                                            |
| ------------------------------ | --------------------------------------------------------- |
| track                          | y 110..278, width 11 px                                   |
| left card                      | x 921..931                                                |
| right card                     | x 1162..1172                                              |
| fill colour                    | BGR (30, 208, 79)                                         |
| read params                    | `fill_bgr=(30,208,79)`, tolerance 170, min_saturation 100 |
| drain over 4 frames, 3 s apart | 0.953 → 0.722 → 0.491 → 0.254                             |

Interpretation: **monotonic drain = urgency** (smaller = more urgent). It is a
_fraction_, not seconds. `UNVERIFIED`: that it is literally the customer's
patience deadline — it is the only reading that drain monotonically and it sits
on the customer's card, but no in-game confirmation exists.

### 3.4 Menu identities

Six dishes (from user screenshots of the in-game menu):

`Burger`, `Soda`, `Pizza` (the game spells it **"Piza"**), `Es Krim`,
`Kentang Goreng`, `Ayam Goreng`.

Harvested with `tools/harvest_menu.py` → templates named `order:<dish>` (plus
`order:fries_row2`, `order:chicken_row2` variants). Menu icons match icons
**inside live order cards** (pizza conf 0.858 / 0.865), so menu art generalises
to gameplay art.

Alias mapping (`BUILTIN_ALIASES` in `core/order_detector.py`): `piza→pizza`,
`es_krim→icecream`, `kentang/kentang_goreng→fries`, `ayam/ayam_goreng→chicken`,
`minuman/cola→soda`.

### 3.5 Live sessions actually run (ticket-safe)

| Run                  | Result                                          |
| -------------------- | ----------------------------------------------- |
| bounded 23 s (run 1) | 5 frames, orders soda×3 detected, ticket 1 → 1  |
| bounded 23 s (run 2) | 3 customers: icecream, soda, burger             |
| bounded 23 s (run 3) | 4 orders: burger, fries, fries_row2, pizza      |
| passive recording    | **101 frames, 1612x720, 16.8 s, MP4 playable**  |
| behaviour tracking   | 9 order-set changes, 21 active / 13 idle frames |

### 3.6 Negative result: there is no per-machine countdown (so far)

Checked on rendered frames (fryer bubbling, grill, oven, soft-serve, drink
dispenser): **no timer number or clock icon attached to any machine.**

- The two numbers on a card (e.g. `11`, `22`) are **points**, not timers.
- The only clock on screen is the **session bar top-centre** (icon x 661..715,
  digits x 802..829).
- `UNVERIFIED`: whether a station shows a countdown _after_ it is tapped. The
  machine has not been tapped with a timer ROI calibrated yet.

This directly contradicts an earlier assumption ("machine shows ~3 s
countdown"). The recording is the evidence; the assumption is retired.

### 3.7 Gameplay blocker observed

Frame from the passive recording shows the banner **"Bahan tidak tersedia:
Bawang Bombai"** — the run stopped because an ingredient was unavailable. Any
recipe model must account for ingredient shortage, not just time.

### 3.8 Session timer behaviour (suspicious)

Across 10 s of steady gameplay the top bar stayed at **0.90 → 0.92**.
`UNVERIFIED`: it may be a session _progress_ bar rather than a countdown. Do not
use `timer_ratio` as seconds until this is measured.

---

## 4. Rules that must never be broken

1. **No invented mechanics.** Coordinates, recipes, and station behaviour come
   from recorded frames or from the user. `assets/recipes/*.yaml` only cook when
   `validated: true`; the scheduler refuses otherwise, by design.
2. **No force-close of the game.** The user forbids it (`kill_enabled=False` by
   default; `force_stop()` logs
   `"force-stop refused (kill disabled by policy)"`). Recording is passive: it
   stops capturing, it does not stop the game. The opt-in escape hatch is
   `--bounds kill` / `kill_enabled=True`, and must be requested explicitly.
3. **One tap at a time, only where the user allows.** Live experiments are
   bounded, and the only sanctioned tap so far is "Mulai" in the lobby.
4. **Never tap purchase / top-up / transaction UI.** Forbidden zones and a
   transaction block exist in `core/action_executor.py`.
5. **Do not claim success without evidence.** If a run produced 0 frames, say 0
   frames.
6. **Ask before spending a resource.** Each session costs a ticket; a failed run
   still burns one (one was burned by a bug — see §8).

---

## 5. Architecture (module map)

| Module                      | Responsibility                                                                        |
| --------------------------- | ------------------------------------------------------------------------------------- |
| `core/types.py`             | `Point`, `Box`, `Detection`, `FrameRecord`, `GameObservation`                         |
| `core/timing.py`            | `Clock`, `RateLimiter`, `hash_bytes`                                                  |
| `core/config.py`            | `DEFAULT_CONFIG`, YAML load, dot-path access                                          |
| `core/adb_controller.py`    | `adb devices`, screencap, tap, swipe, `FakeRunner` for tests                          |
| `core/screen_capture.py`    | `AdbCapture`, PNG decode/encode, `diff_score`                                         |
| `core/recorder.py`          | session recording + `ReplayCapture` (frames.jsonl)                                    |
| `core/layout_profile.py`    | ROIs, anchors, scaling to any resolution, forbidden zones                             |
| `core/vision_engine.py`     | `TemplateLibrary`, multiscale matching, `measure_progress_station`, `TemporalTracker` |
| `core/card_meter.py`        | `read_vertical_meter` (deadline meters), hue/BGR modes                                |
| `core/countdown.py`         | `digit_countdown` (OCR-free digit matching), `ProgressDrain`                          |
| `core/order_detector.py`    | customers, order cards (multi-item + quantity), canonical dish keys, stations, shortage banners |
| `core/recipe_engine.py`     | recipe schema, validation gate, execution plan                                        |
| `core/cooking_scheduler.py` | deterministic priority scheduler: station compatibility, per-slot busy, capacity, shortages |
| `core/shop_state.py`        | read-only ShopObservation → ShopState → CookConstraints; recommendations never buy    |
| `core/action_verification.py` | semantic serve proof from order-card deltas (never a screen diff)                    |
| `core/state_machine.py`     | loop: observe → decide → act → verify, recovery, metrics, serve confirmation          |
| `core/decision_engine.py`   | action selection + Jev arbitration for ambiguous states                               |
| `core/jev_client.py`        | provider A/B adapter, rate limit, cache, validation, fallback                         |
| `core/action_executor.py`   | guarded tap/swipe, screen-change verification, dedupe                                 |
| `core/presentation.py`      | debug overlay / preview                                                               |
| `core/entry_gate.py`        | detect + tap the lobby "Mulai" button                                                 |
| `core/ticket_guard.py`      | ticket reading, bounded/passive sessions, watchdog                                    |

### Tools

| Tool                                                    | Purpose                                                 |
| ------------------------------------------------------- | ------------------------------------------------------- |
| `tools/record_video.py`                                 | bounded/passive MP4 recording via ADB→ffmpeg            |
| `tools/extract_frames.py`                               | ffmpeg frame extraction (`--fps`, `--every`)            |
| `tools/track_behavior.py`                               | decode a clip, per-frame detections + activity timeline |
| `tools/capture_bounded.py`                              | 23 s ticket-safe capture with detection per frame       |
| `tools/test_countdown_press.py`                         | countdown-gated single press test                       |
| `tools/read_ticket.py`                                  | read the lobby ticket counter                           |
| `tools/zoom_crop.py`                                    | crop + upscale a region for visual inspection           |
| `tools/harvest_menu.py`                                 | harvest dish icons from menu screenshots                |
| `tools/probe_meter.py`, `tools/probe_meter_geometry.py` | deadline meter measurement                              |
| `tools/calibrate.py`, `tools/calibrate_real.py`         | interactive / real-frame calibration                    |
| `tools/record_session.py`, `tools/replay_session.py`    | offline record & replay                                 |
| `main.py`                                               | `doctor`, `record`, `run`, `calibrate`, `replay`        |

---

## 6. Current state — honest ledger

### Works

- ADB connection, screencap, tap, game launch.
- Lobby detection + Mulai tap + ticket reading.
- Menu/order identification from live frames (6 dishes + aliases).
- Deadline meter measurement on order cards.
- Ticket-safe bounded sessions (watchdog, passive mode, no force-close).
- Recording → ffmpeg extraction → behaviour tracking.
- 162 tests green, including real-frame regression tests.
- Multi-item order cards (`OrderItem` with quantity/remaining) and shortage detection.
- Scheduler honours recipe→station compatibility, per-slot busy state, verified
  station capacity, locked food and round length; repeated failures back off.
- Serve is only counted when the customer's card actually changes (semantic
  proof, `core/action_verification.py`) — a screen diff is never enough.
- Shop intelligence is read-only and provenance-gated (`local_screenshot` only);
  nothing is purchasable from code.
- Detection is ~19x faster after fixing `detect_any(names=[])` (full-frame scan)
  and pointing `vision.profile_path` at the measured profile:
  1378 ms → 127 ms per frame on stored 1612x720 frames.

### Does not work yet

| Gap                                                                          | Why it blocks                                                               |
| ---------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `assets/profiles/default.yaml` is UNCALIBRATED (`base_width: 0`, `rois: {}`) | only the partial `itel_p661n_1612x720.yaml` exists; `vision.profile_path` now points at it |
| No `station:*` templates                                                     | station detection returns 0 stations on live frames                         |
| No countdown ROI (`timer:<station>` anchors)                                 | "almost ready" gating unproven                                              |
| No validated recipe                                                          | scheduler refuses to cook                                                   |
| No `shortage:*` template                                                     | the banner is modelled but cannot be detected yet                           |
| No `product:*` template under a station                                       | `COLLECT_READY_ITEM` cannot fire on live frames                             |
| No shop screenshot                                                           | `ShopState` is empty, so no constraints apply and no recommendation is possible |
| Capture rate ~1.3 fps                                                        | too slow for reaction-driven play; needs scrcpy or `screenrecord` path      |
| `timer_ratio` meaning                                                        | likely progress, not seconds                                                |
| `--every N` extraction                                                       | `-vsync` removed in ffmpeg n9 → use `--fps`                                 |

### Not implemented on purpose

- Any tap inside the minigame is disabled until a station is calibrated and the
  user asks for it.
- Jev decisions stay off (`jev.enabled: false`) with no API key present.

---

## 7. Known pitfalls (each one cost real time)

1. `detect_any(names=...)` must match names **exactly**; a `product:*` query
   once ran `station:*` templates and produced bogus products.
2. Template **file names are not labels** — only sidecar JSON `name` fields with
   a semantic prefix (`order:`, `station:`, `product:`, `customer`) count.
3. Multiscale duplicates: IoU is useless across scales (0.9x vs 1.0x overlaps
   ~0.8). Dedupe by centre distance ≤ 0.45 × min box side.
4. Bubble→card matching: nearest icon **above** the card (`dy ≥ 0`,
   `dy ≤ 4 × card height`), each icon consumed once.
5. `screen_capture.py` must never import `order_detector` (import cycle);
   pure-CV modules (`card_meter.py`) import only `types`.
6. `read_ticket()` must return `TicketReading(None, 0.0)` — never raise — when
   the button region is off-screen (portrait, launcher). A crash here killed a
   whole recording before frame 1.
7. `TicketGuard.poll_until` calls its body as `body(deadline=...)`; a wrapper
   with a different signature raises `TypeError` at run time. `margin` (default
   0.3 s) is subtracted before the first check, so windows shorter than the
   margin run **zero** iterations.
8. ffmpeg needs `-movflags +faststart -flush_packets 1`, otherwise killing the
   recorder leaves an MP4 with no moov atom and **unreadable** (4.7 MB of data
   lost this way).
9. Screencap occasionally returns a truncated PNG
   (`libpng error: PNG input buffer is incomplete`); handle it and continue
   rather than aborting a session.
10. `pkill -f <pattern>` matches the invoking shell too — it can kill your own
    command.

---

## 8. Incidents worth remembering

- **Burned ticket**: a recording run was killed mid-way. The kill path had a
  force-stop in `finally`, which fired first, and the MP4 had no moov atom, so
  the ticket was spent for 0 usable frames. Fix: force-stop is opt-in, MP4 is
  crash-safe, and `read_ticket` no longer crashes on portrait frames.
- **False assumption retired**: "machines show a ~3 s countdown" was assumed and
  built into `core/countdown.py`, then disproved by recording (§3.6). The code
  stays (it is harmless and useful _if_ a timer ROI is ever found) but nothing
  depends on it.
- **Misleading filename**: `game_01.png` actually contained the lobby; renamed
  to `lobby_02.png`. Always confirm frame content before naming it.

---

## 9. Open questions (need the user or a recording)

1. What visual cue tells a human "press the machine now"? (bubbling stops? item
   pops up? card changes?) — this is the §3.6 blocker.
2. Which machine makes which dish, and in what order do ingredients get added?
3. How does the game handle an unavailable ingredient — is there a substitute?
4. Is the top bar a countdown or a progress bar?
5. Does the deadline meter map linearly to seconds?

---

## 10. How to run things

```bash
cd ~/Projects/mlbb-cooking-agent
source .venv/bin/activate

pytest tests/ -q                      # 64 passed, 1 skipped

python main.py doctor                 # device + template + recipe status

# ticket-safe passive recording (never force-closes the game)
python tools/record_video.py --seconds 60 --fps 6 --no-tap --out logs/capture/x.mp4

# bounded capture with per-frame detection
python tools/capture_bounded.py --seconds 23

# extract + analyse
python tools/extract_frames.py logs/capture/x.mp4 --fps 2 --out logs/frames/x
python tools/track_behavior.py logs/capture/x.mp4 --every 3 --out logs/analysis/x
```

---

## 11. Wiki index

| Page                                     | Content                                        |
| ---------------------------------------- | ---------------------------------------------- |
| `docs/wiki/01-device-and-adb.md`         | device, ADB recipes, orientation traps         |
| `docs/wiki/02-vision-and-templates.md`   | matching, template policy, confidence          |
| `docs/wiki/03-orders-and-menu.md`        | cards, dishes, aliases, deadline meter         |
| `docs/wiki/04-stations-and-recipes.md`   | station status, recipe schema, validation gate |
| `docs/wiki/05-ticket-guard.md`           | ticket safety, passive vs kill, watchdog       |
| `docs/wiki/06-recording-and-analysis.md` | record → extract → track pipeline              |
| `docs/wiki/07-decisions-and-jev.md`      | scheduler, state machine, Jev adapter          |
| `docs/wiki/08-testing.md`                | test layout, real-frame fixtures, fakes        |
| `docs/wiki/09-roadmap-and-gaps.md`       | what to build next, in order                   |
| `docs/wiki/10-glossary.md`               | Indonesian↔English UI terms                    |
| `docs/wiki/11-2026-gameplay-knowledge.md`| evidence grades for 2026 gameplay claims      |
| `docs/wiki/12-shop-and-upgrades.md`      | shop/upgrade research and its limits          |
| `docs/wiki/13-shop-state.md`             | read-only ShopState → CookConstraints         |
| `docs/wiki/14-serving-and-verification.md`| why a serve needs card proof                 |
| `docs/wiki/15-performance-baseline.md`   | measured offline decode+detect benchmark      |
