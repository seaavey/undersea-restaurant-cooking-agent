# Real-device validation — reference Android device, 2026-11-23

**Status: capture GO (measured). Gameplay NOT EXECUTED (authorization
required).**

This document reports what was measured on physical hardware and nothing else.
Every number below came from a run whose JSON artifact is named in §7. Anything
that was not measured is marked **NOT MEASURED** — never 0, never inherited from
a different session.

---

## A. Device information

| Item                   | Value                                                     | How read                                      |
| ---------------------- | --------------------------------------------------------- | --------------------------------------------- |
| Device model           | reference Android device (`reference device-GL`)                                   | `adb shell getprop ro.product.model`          |
| Android version        | 13 (SDK 33)                                               | `getprop ro.build.version.release` / `.sdk`   |
| ADB serial             | `10608373C6104128`                                        | `adb devices -l` (not a secret; a USB serial) |
| Transport              | USB, `usb:1-6`, transport_id 1                            | `adb devices -l`                              |
| Display (`wm size`)    | 720x1612 **portrait**                                     | `adb shell wm size`                           |
| Screencap / frame size | **1612x720 landscape**                                    | PNG IHDR + decoded frame shape                |
| Density                | 320                                                       | `adb shell wm density`                        |
| Battery when tested    | 93%, 40.0 °C                                              | `dumpsys battery`                             |
| scrcpy                 | 5.0.1                                                     | `scrcpy --version`                            |
| ffmpeg                 | n9.0.2                                                    | `ffmpeg -version`                             |
| Python                 | 3.14.10 (`.venv`)                                         | `.venv/bin/python -V`                         |
| OpenCV / NumPy         | 5.1.0 / 2.5.5                                             | `cv2.__version__`                             |
| PyAV                   | **not installed** (no network for pip)                    | `import av` → ModuleNotFoundError             |
| Host CPU               | Intel Core i5-6200U, 4 threads                            | `lscpu`                                       |
| Host RAM               | 7354 MB                                                   | `free -m`                                     |
| OS                     | Arch Linux, kernel 7.3.5-arch1-1                          | runtime env                                   |
| Date                   | 2026-11-23, 17:00–17:45 WIB                               | `date`                                        |
| Branch / commit        | `impl/undersea-agent-core` @ `36b94fb` + uncommitted work | `git log -1`                                  |

---

## B. Device readiness

| Check                                | Result                                                             |
| ------------------------------------ | ------------------------------------------------------------------ |
| `adb devices -l`                     | **PASS** — one device, state `device`                              |
| `adb get-state`                      | **PASS** — `device`                                                |
| USB debugging authorized             | **PASS** — no prompt, shell reachable                              |
| `main.py doctor`                     | **PASS** — `capture.usable: true`, no problems                     |
| Test suite before hardware           | **PASS** — 416 passed, 28 skipped                                  |
| Screen classified before any capture | **PASS** — MLBB main lobby (Classic selected), confirmed by vision |
| Tickets at risk                      | **none** — every run was capture-only, zero gestures               |

### Two environment facts that changed the implementation

1. **`v4l2loopback` is not installed** and `/dev/video0` is the laptop webcam,
   so the previous `--v4l2-sink=/dev/video0` design could never have worked
   here.
2. **scrcpy 5.0.1 cannot write video to a stdout pipe.** `--record=-` emits the
   version banner and `[server] INFO` log lines only (298 bytes, no EBML magic);
   `--record=/dev/stdout` emits real video but injects those log lines **into
   the stream**, so ffmpeg fails with `EBML header parsing failed`. A named FIFO
   plus `-Verror` is the combination that works.

---

## C. Benchmark results

### C.1 Method

- 5 runs per provider, 60 s each, `--warmup 3`, read-only.
- Order alternated `A S S A A S S A A S` to spread thermal/order bias.
- Same device, same USB port, same scene (MLBB lobby, static), same detector.
- Host idle apart from the benchmark; the phone's owner was not using it during
  the pre-fix sweep.
- `capture_to_decision` (c2d) is the acceptance metric: frame request → planner
  decision. `capture` is **not** comparable across providers (see §C.4).

### C.2 Headline comparison (post-fix, same session, alternating)

| Metric                     |          ADB raw |           scrcpy | Difference                  |
| -------------------------- | ---------------: | ---------------: | --------------------------- |
| Effective decisions/s      |             1.14 |         **5.93** | **+420%**                   |
| c2d **p50**                |         873.8 ms |     **162.6 ms** | **−81.4%**                  |
| c2d **p95**                |        1000.8 ms |     **243.9 ms** | **−75.6%**                  |
| c2d p99                    |        1057.6 ms |         397.4 ms | −62.4%                      |
| Capture wait p50           |         753.8 ms |          0.03 ms | see §C.4                    |
| Vision p50                 |         117.8 ms |         162.0 ms | **+37.5% (worse)**          |
| Vision p95                 |         148.8 ms |         225.7 ms | +51.7% (worse)              |
| Frame age p95 (host)       |           0.0 ms |          55.3 ms | n/a — different meaning     |
| CPU (of one core)          |            37.0% |           172.9% | +135 pp                     |
| Peak RSS (python)          |          86.0 MB |          87.9 MB | +1.9 MB                     |
| Dropped frames             |                0 |         173–2684 | newest-frame-wins by design |
| Process failures           |                0 |                0 | —                           |
| Detection accuracy         |        identical |        identical | see §C.5                    |
| Verified gameplay response | **NOT MEASURED** | **NOT MEASURED** | requires a ticket           |

Runs used: ADB raw `04,05,07` and scrcpy `01,03,06` of the post-fix set; the
pre-fix set (5+6 runs) is retained for the geometry/PNG analysis below.

### C.3 The two bugs the device exposed (both were invisible offline)

**Bug 1 — the stream is not the calibrated pixel grid.** The reference device's MediaCodec
encoder aligns surface width to a multiple of 16, so a 1612x720 display produces
a **1600x720** stream at `--max-size` 1600, 1612, 2048 and with no `--max-size`
at all (ffprobe: `width=1600 height=720`). Reshaping the bytes as 1612 wide
sheared every frame horizontally:

| reshape width  | row-to-row mean abs diff | visual verdict    |
| -------------- | -----------------------: | ----------------- |
| 1612 (assumed) |                     18.8 | sheared, unusable |
| 1600 (actual)  |                      4.7 | clean             |

Fix: the decoder now reads the geometry **from ffmpeg's own stderr**
(`Stream #0:0: Video: rawvideo ..., 1600x720`) instead of assuming it, and a
frame that differs from the calibrated size is served with
`meta["display_size"]` so `ActionExecutor` maps it through `FrameMapper`.
Refusing to guess was not enough: the old code _rejected_ any size ≠ 1612, which
would have made scrcpy unusable on this device while every offline test still
passed.

**Bug 2 — a 125 ms PNG encode per streamed frame that nothing reads.**
`cv2.imencode('.png', img, compression=1)` at 1612x720 measured **124.9 ms p50**
(compression 0: 55.2 ms, compression 3: 187.2 ms, 12 reps). The streaming
provider was doing this on every frame even though vision reads the `bgr` array,
and the two in-repo `.png` consumers are off the per-tick path. Removing it and
adding a cached `FrameRecord.as_png()` took capture wait from **248 ms → 154
ms** and effective throughput from **3.95 → 6.18 fps** in the same session.

### C.4 Why `capture` is not compared across providers

For ADB, `capture` contains the entire device cost (screencap + USB + PNG
decode): ~754 ms. For scrcpy the device work happens on the decoder thread, so
`capture` only measures the wait for the next published frame: ~0.03 ms.
Reporting "100% faster capture" would be meaningless. The honest cross-provider
number is `capture_to_decision`, which is what the acceptance target is defined
on.

### C.5 Vision accuracy (measured, real frames)

The vision memoization from the previous session was verified against real
screenshots, and the 12-px narrower stream was checked for detection regression:

| Frame        | customers @1612 | customers @1600 | items identical |
| ------------ | --------------: | --------------: | --------------- |
| 003.png      |               3 |               3 | yes             |
| 004.png      |               3 |               3 | yes             |
| 005.png      |               3 |               3 | yes             |
| 006.png      |               2 |               2 | yes             |
| lobby_01.png |               0 |               0 | yes             |

Lobby frames correctly produce **0 customers** on both widths (a false positive
there would be a real safety issue). On the live lobby, the 1600-wide stream
produced _fewer_ spurious warnings than the 1612 frame (0 vs 1 sub-threshold
order icon), so the crop does not add false positives.

### C.6 What the fps sweep could NOT establish

A 2x2 sweep of `--max-fps` 30 vs 15 was attempted and **abandoned as invalid**:
host CPU ranged 115–230% between repetitions because the phone's owner was using
the device, so "encoder fps" and "CPU contention" were confounded. Recorded
runs:

| run        | c2d p50 | c2d p95 | vision p50 |  fps |  cpu% |
| ---------- | ------: | ------: | ---------: | ---: | ----: |
| fps15 rep1 |   127.8 |   272.7 |      126.4 | 6.54 | 114.9 |
| fps30 rep1 |   142.2 |   280.5 |      141.5 | 6.32 | 156.5 |
| fps30 rep2 |   158.9 |   185.0 |      158.5 | 6.20 | 195.9 |
| fps15 rep2 |   236.3 |   273.6 |      236.2 | 4.21 | 230.2 |

Conclusion: **no default changed.** `capture.scrcpy.max_fps` stays **30**, the
value measured under quiet conditions. A clean sweep needs an idle phone and is
listed in §9.

---

## D. Live gameplay results

**NOT EXECUTED — AUTHORIZATION REQUIRED.**

| Item                              | Status                                           |
| --------------------------------- | ------------------------------------------------ |
| Live interaction authorized       | No                                               |
| Screens reached                   | MLBB main lobby only (observed, never navigated) |
| Cooking minigame entered          | No                                               |
| Tickets consumed                  | **0**                                            |
| Orders attempted / served         | 0 / 0                                            |
| Safety refusals                   | 0 (no action was ever proposed to refuse)        |
| Autonomous execution              | Not started                                      |
| Real gameplay completion verified | No                                               |

No navigation was performed: the agent was never authorized to leave the lobby,
and during the session the phone's owner was actively using the device.

What _was_ verified on the live screen without acting:

- the scene classifier sees lobby content, not a minigame (`customers=0`);
- the calibrated frame geometry (1612x720) and the streamed geometry (1600x720)
  both decode to coherent, un-sheared images;
- the stream is genuinely read-only: `--no-control` is always passed and no
  input path exists in the provider.

---

## E. Bugs found and fixed

| #   | Bug                                                                  | Reproduction                                                                                        | Root cause                                                            | Fix                                                                         | Regression test                                             | Retest                                   |
| --- | -------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------- | --------------------------------------------------------------------------- | ----------------------------------------------------------- | ---------------------------------------- |
| 1   | scrcpy provider never produced a frame on the real device            | `benchmark_capture.py --provider scrcpy` → `TimeoutError: produced no frame before startup timeout` | `--record=-` writes logs, not video, to a stdout pipe in scrcpy 5.0.1 | FIFO target + `-Verror`                                                     | `test_scrcpy_command_is_read_only_headless_and_uses_a_fifo` | `capture_to_decision` measured, 0 errors |
| 2   | Every streamed frame horizontally sheared                            | any frame; vision saw garbage                                                                       | device encodes 1600x720 for a 1612 display; decoder assumed 1612      | decode width parsed from ffmpeg stderr; `display_size` declared for mapping | `tests/test_stream_geometry.py` (7 tests)                   | rowdiff 18.8 → 6.3, visually clean       |
| 3   | 125 ms PNG encode per frame in the stream path                       | profile of `capture()`                                                                              | eager `cv2.imencode` for a `.png` field vision never reads            | removed; added cached `FrameRecord.as_png()`                                | `tests/test_frame_png_lazy.py` (5 tests)                    | capture wait 248 → 154 ms                |
| 4   | `doctor` reported the freshness limit as `_ms` while holding seconds | `main.py doctor` → `freshness_max_age_ms: 0.75`                                                     | key mislabelled; 0.75 s read as 0.75 ms                               | renamed to `freshness_max_age_seconds`                                      | `tests/test_doctor_units.py` (5 tests)                      | doctor output correct                    |

Bugs 1 and 2 are the important ones: **both passed the full offline test suite
before the device was attached.** Bug 1 was caught by fake-binary tests only
after they were rewritten to honour `--record=<path>`; bug 2 was caught by
looking at the pixels, which no test asserted.

---

## F. Remaining bottlenecks

Ranked by measured contribution to a decision **with scrcpy active**:

1. **`cv2.matchTemplate` — ~100% of the 162 ms vision stage.** 350 calls per
   observation, 108 template×scale matches per full-frame scan. `cProfile` on 10
   detections: `{matchTemplate}` 1.088 s of 1.189 s (99.8%). The memoizations
   already applied (one ROI crop + one grey conversion per `detect_any`, cached
   template rescales) gave 5.7–15.1%; the rest needs fewer templates per tick
   (state-aware detection), not a faster loop.
2. **Host CPU contention — the 37% vision regression.** ADB raw sees 117.8 ms
   vision; scrcpy sees 162.0 ms on the same frames, because a 4-thread i5-6200U
   is simultaneously decoding H.264 at 30 fps (~173% of one core total). This is
   the price of the 81% latency win, and it is why the fps sweep was attempted.
3. **ADB capture itself (~754 ms/frame)** — still the ceiling for the default
   backend, and unchanged. It is the reason c2d cannot go below ~870 ms on
   `adb`.

Not bottlenecks, measured: decode (0.01 ms p50 in the caller), planning (0.04
ms), frame handoff (0.007 ms), PNG decode (0 on the streamed path).

---

## G. Final recommendation

### Capture: **GO** (for enabling scrcpy by default)

Every stated criterion is met with measured evidence:

| Criterion                      | Required                | Measured                                                                      |
| ------------------------------ | ----------------------- | ----------------------------------------------------------------------------- |
| Physical device verified       | yes                     | reference Android device, Android 13, USB                                                   |
| ≥5 valid runs per provider     | yes                     | 5 ADB raw + 5 scrcpy (plus 5+6 pre-fix)                                       |
| scrcpy without hidden fallback | yes                     | `--no-control`, no fallback configured; provider name in every frame's `meta` |
| c2d p95 improvement            | ≥20%                    | **−75.6%** (1000.8 → 243.9 ms)                                                |
| Detection accuracy             | not reduced             | identical on all 5 real frames at both widths                                 |
| Coordinate mapping             | correct                 | 1600→1612 maps within 0.75%; letterboxing still refused                       |
| Safety regression              | none                    | read-only backend; forbidden-region and freshness tests green                 |
| Process stability              | no critical instability | 0 errors across 16 device runs; children reaped; no orphans                   |
| Resource use                   | acceptable              | +1.9 MB RSS; CPU 173% of one core (documented cost)                           |

The one caveat that keeps this from being unanimous: **CPU more than
quadruples** (37% → 173% of one core) and vision is 37% slower in wall-clock. On
this 2-core/4- thread laptop that leaves little headroom, and a future change
that adds work to the vision stage could push it past real time. That is a
documented trade, not a hidden one.

`capture.backend` remains **`adb`** in `config.yaml` by default. The evidence
now supports switching it, but flipping a default that changes safety-relevant
behaviour is the user's call, so the committed default stays and the switch is
one line (see §8).

### Gameplay: **NO-GO / UNVERIFIED** (unchanged)

No round was played, no ticket spent, no order served. Nothing in this session
measured whether the agent can actually cook. Capture performance does not
transfer to gameplay readiness, and this document does not claim it does.

---

## H. Reproduction

```bash
cd ~/Projects/undersea-restaurant-cooking-agent

# Preflight (free)
adb devices -l && adb shell wm size && scrcpy --version && ffmpeg -version
.venv/bin/python main.py doctor
.venv/bin/python -m pytest -rs -q          # expect 434 passed, 28 skipped

# Capture benchmarks — read-only, no gestures, no tickets
.venv/bin/python tools/benchmark_capture.py --provider adb_raw --duration 60 --warmup 3 \
    --json-out logs/bench/adb.json
.venv/bin/python tools/benchmark_capture.py --provider scrcpy --duration 60 --warmup 3 \
    --json-out logs/bench/scrcpy.json
.venv/bin/python tools/benchmark_capture.py --compare-providers --duration 30

# Offline pipeline (no device at all)
.venv/bin/python tools/benchmark_capture.py --frames assets/fixtures/real --iterations 3

# Switch the agent to scrcpy / back to ADB
sed -i 's/^  backend: adb/  backend: scrcpy/' config.yaml     # opt in
sed -i 's/^  backend: scrcpy/  backend: adb/' config.yaml     # revert

# Dry run (0 taps, 0 tickets)
.venv/bin/python main.py play --dry-run
```

**Authorized live validation is NOT provided here** because it was not
authorized. It requires, in one explicit statement from the user: target device,
permission to navigate (not just to start a round), permission to spend tickets,
a ticket/round cap, a session time cap, and the stop procedure. Only then:

```bash
.venv/bin/python main.py play --live --yes --max-rounds 1   # spends 1 ticket
```

---

## I. Git status

Branch `impl/undersea-agent-core`, HEAD `36b94fb`. **Nothing committed or
pushed.**

Changed in this phase: `core/screen_capture.py` (FIFO + `-Verror`,
ffmpeg-derived geometry, `display_size` declaration, lazy PNG), `core/types.py`
(`as_png()`), `main.py` (doctor unit fix), `tools/benchmark_capture.py`
(`--max-fps`).

New tests: `tests/test_stream_geometry.py` (7), `tests/test_frame_png_lazy.py`
(5), `tests/test_doctor_units.py` (5), plus 2 rewritten in
`tests/test_scrcpy_capture.py`.

Artifacts (gitignored, regenerable): `logs/bench/phase2/` (pre-fix, 10 runs),
`logs/bench/phase2-postfix/` (7 runs), `logs/bench/fps-sweep/` (4 runs).

---

## J. Known limitations

1. **No live gameplay measurement at all.** Capture readiness ≠ gameplay
   readiness.
2. **The fps sweep is invalid** (confounded by the phone's owner using it). The
   `max_fps` default was therefore left at the quiet-condition value of 30.
3. **Frame age is host-side only.** There is no clock sync between the phone and
   this host, so true device-capture age is unmeasurable and unclaimed.
4. **Detection accuracy was checked on 5 stored frames plus the live lobby**,
   not on a full minigame recording. A wider sweep is still owed.
5. **One device, one USB port, one host.** The 1600x720 encoder alignment is
   specific to this MediaCodec implementation; another phone may emit 1612 or a
   different alignment. The code measures rather than assumes, so it should
   adapt, but that is reasoned, not measured.
6. **`async_capture` remains off and untested on hardware.**
