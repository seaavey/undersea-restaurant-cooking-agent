# Capture backend benchmark — ADB vs scrcpy H.264 streaming

**Status: partially measured.** The host-side pipeline (decode, vision, planner)
is measured and reproducible. The device-side numbers (capture latency,
end-to-end gameplay response) are **NOT MEASURED in this run**: the phone was
not attached to ADB when this document was written (`adb devices` returned an
empty list, and no USB device matching the reference Android device appeared in the USB tree).
Every cell that depends on a live device is marked NOT MEASURED — never 0, never
inherited from a previous session without saying so.

---

## 1. Environment

| Item               | Value                                        | How it was read                            |
| ------------------ | -------------------------------------------- | ------------------------------------------ |
| Date               | 2026-11-23, ~16:00 WIB                       | `date`                                     |
| Branch             | `impl/undersea-agent-core`                   | `git branch --show-current`                |
| HEAD commit        | `36b94fb` (+ uncommitted working tree)       | `git log -1 --oneline`                     |
| Host CPU           | Intel Core i5-6200U (4 threads)              | `lscpu`                                    |
| Host RAM           | 7354 MB total, ~4.1 GB in use                | `free -m`                                  |
| OS                 | Arch Linux, kernel 7.3.5-arch1-1             | uname via runtime env                      |
| Python             | 3.14.10 (`.venv`)                            | `.venv/bin/python -V`                      |
| OpenCV             | 5.1.0 (`opencv-python-headless`)             | `cv2.__version__`                          |
| scrcpy             | 5.0.1                                        | `scrcpy --version`                         |
| ffmpeg             | n9.0.2                                       | `ffmpeg -version`                          |
| ADB                | 1.0.41 (37.0.0p1)                            | `adb version`                              |
| Device             | reference Android device, **NOT ATTACHED during this run** | `adb devices` → empty                      |
| Game scene         | **NOT MEASURED** (no device)                 | —                                          |
| Capture resolution | 1612x720 landscape (calibrated profile)      | `assets/profiles/reference_1612x720.yaml` |

### Environment findings that changed the design

1. **`v4l2loopback` is not installed on this host** (`modinfo v4l2loopback` →
   module not found) and `/dev/video0` is the laptop's _Integrated Camera_. The
   previous `ScrcpyStreamCapture` used `--v4l2-sink=/dev/video0`, which would
   either fail or mirror the webcam. It also failed its own test suite. That
   path was replaced, not patched.
2. **scrcpy 5.0.1 refuses `--record=-` without `--record-format`**: it prints
   `ERROR: No format specified for "-" (try with --record-format=mkv)`. With
   `--record-format=mkv` it streams a real MKV to stdout, which needs no kernel
   module.
3. **`-fflags +nobuffer` breaks a piped MKV.** Measured on an identical 6 s
   clip: 626,745,600 bytes decoded with the flag absent, **0 bytes** with
   `+nobuffer`. The flag is documented below as a trap; the decoder uses
   `-probesize 500000 -analyzeduration 0` instead.

---

## 2. What each number means (read before comparing rows)

These metrics are **not interchangeable**, and the whole point of separating
them is that "30 fps video" is not "30 decisions per second".

| Metric                       | Definition                             | Caveat                                                                                                                                                                                                                |
| ---------------------------- | -------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `capture`                    | Caller wait for a usable frame         | Polling backend: includes device capture + USB + encode. Streaming: wait for the next published frame only, because device work happened on another thread. **Direct comparison understates the stream's advantage.** |
| `decode`                     | H.264/PNG decode time                  | Streaming backends decode asynchronously, so this is reported from the decoder, not the caller.                                                                                                                       |
| `vision`                     | Detectors on one frame                 | Same code for every provider.                                                                                                                                                                                         |
| `plan`                       | Scheduler/planner decision             | Same code for every provider.                                                                                                                                                                                         |
| `capture_to_decision`        | frame request → planner decision       | **The honest cross-provider number.** This is what the acceptance target is defined on.                                                                                                                               |
| `frame_age`                  | Host residence time (published → read) | **Host-side only.** The phone and this host share no synchronised clock, so true device-capture age is NOT MEASURED and is never claimed.                                                                             |
| `verified gameplay response` | Action → observed game state change    | NOT MEASURED: requires a live ticketed session, which was not authorised.                                                                                                                                             |

Additional honesty notes:

- A **frame that passes the freshness check is "recently received", not
  "captured just now"**. `meta["frame_age_semantics"] == "host_reception"`
  records that.
- **Cold start is reported separately** (`cold_start_capture_ms`). The first
  scrcpy frame pays for the server push, probe and first keyframe; averaging it
  into per-frame latency would misreport steady state.
- `dropped_frames` counts frames the producer published that no consumer read
  (latest-frame-only skipping). It is **not** lost data.

---

## 3. Results

### 3.1 Host-side pipeline, real stored frames (measured)

`tools/benchmark_capture.py --frames assets/fixtures/real --iterations 3` on
real 1612x720 screenshots. Reproduces the historical baseline within noise.

| Stage                                    | p50 (ms) | p95 (ms) | mean (ms) | max (ms) |
| ---------------------------------------- | -------: | -------: | --------: | -------: |
| `decode_png`                             |     50.7 |     51.9 |      50.3 |     52.1 |
| `order_detect` (**before** optimization) |    128.1 |    129.2 |     127.1 |    129.3 |
| `diff_score`                             |    111.1 |    112.4 |     110.8 |    112.6 |
| `synthetic_cycle` (decode+detect+plan)   |    179.1 |    181.1 |     178.8 |    181.3 |

End-to-end offline cycle rate: **2.14 cycles/s** (historical figure: ~2.05 —
same hardware, same measurement, within noise).

This confirms the historical `~129 ms p50` order-detection number rather than
assuming it.

### 3.2 Vision optimization (measured, verified identical)

Profiling showed `cv2.matchTemplate` at **99.8%** of `detect()` (350 calls per
observation, 108 template×scale combinations per full-frame scan). Two pure
memoizations were applied:

- the ROI is cropped and grey-converted **once per `detect_any` call** instead
  of once per template (`cvtColor` on a 1142×260 ROI ≈ 1.9 ms × 25 templates);
- scaled template copies are resized once and cached per `(scale, channels)`.

Measured on the 5 real screenshots, 5 repetitions each, `tracker` reset per run:

| Frame        | before p50 (ms) | after p50 (ms) |      delta | detections identical |
| ------------ | --------------: | -------------: | ---------: | -------------------- |
| 003.png      |           129.5 |          110.0 | **−15.1%** | yes                  |
| 004.png      |           119.5 |          108.3 |  **−9.4%** | yes                  |
| 005.png      |           118.0 |          111.3 |  **−5.7%** | yes                  |
| 006.png      |           118.7 |          109.7 |  **−7.6%** | yes                  |
| lobby_01.png |           116.3 |          105.9 |  **−8.9%** | yes                  |

"Identical" means the full `(customer id, [(food, quantity)])` structure matched
exactly on every frame — not merely "something was still detected".
`tests/test_vision_memoization.py` pins that equality for the synthetic
fixtures.

### 3.3 scrcpy decode pipeline, real-time paced source (measured)

No device, so the stream was generated from an H.264/MKV clip at the calibrated
resolution and read with `ffmpeg -re` (native 30 fps rate), which is what a live
device stream does. **This measures the host pipeline, not the phone.**

| Metric                                      |                 Value |
| ------------------------------------------- | --------------------: |
| Frames decoded by the provider              | 403 (in 12.96 s wall) |
| Frames read by the consumer                 |                   240 |
| Read rate                                   |              18.5 fps |
| Provider startup (fake source, no adb push) |               0.178 s |
| Cold-start capture wait                     |              178.6 ms |
| `capture` wait p50 / p95 / p99              | 53.2 / 57.9 / 66.3 ms |
| `frame_image` (cached array) p50 / p95      |    0.0067 / 0.0155 ms |
| CPU (python + scrcpy-sim + ffmpeg)          |      137% of one core |
| Peak RSS (python)                           |                 84 MB |

**Interpretation, stated conservatively:** the host can decode this stream at
~31 fps (403 frames / 12.96 s) while the consumer reads 18.5 fps of it. Decode
is therefore **not** the bottleneck on this laptop; the ~50 ms floor in
`capture` is the frame interval plus buffer wakeup, not a cost the phone pays.
With no device attached, a real scrcpy `capture_to_decision` cannot be measured.

The un-paced variant of the same test showed `capture` p50 = 77.5 ms and a
reader bottleneck — that number is an artifact of the file source and is **not**
used for any claim.

### 3.4 Provider comparison on a device

| Metric                       |      ADB PNG |      ADB raw | scrcpy H.264 |
| ---------------------------- | -----------: | -----------: | -----------: |
| Frame throughput             | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| Frame acquisition/decode p50 | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| Frame acquisition/decode p95 | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| `capture_to_decision` p50    | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| `capture_to_decision` p95    | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| CPU usage                    | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| Peak RAM                     | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| Dropped frames               | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| Detection accuracy           | NOT MEASURED | NOT MEASURED | NOT MEASURED |
| Verified gameplay response   | NOT MEASURED | NOT MEASURED | NOT MEASURED |

Historical device-side figures from earlier sessions (ADB PNG 849–997 ms, ADB
raw 487–574 ms) are **prior observations, not measurements from this run**, and
are deliberately not placed in the comparison table above.

---

## 4. Bottleneck analysis

Ranked by measured contribution to a decision on this hardware:

1. **`cv2.matchTemplate` — ~100% of vision time.** 350 calls per observation.
   The memoizations took 5.7–15.1% off it; the remaining cost is the matcher
   itself. The next real lever is running fewer templates per tick (state-aware
   detection) or a smaller ROI, **not** a faster loop. Cutting `multiscale` is
   available but would change detection behaviour and was not done.
2. **ADB capture (historical 0.63–0.85 s/frame)** — by far the largest single
   term whenever a device is attached, and the reason a 0.02 s tick never
   produced 0.02 s responsiveness. This is the term the scrcpy provider targets.
   NOT MEASURED in this run.
3. **`diff_score` + re-decode on the verify path** — 111 ms standalone in the
   offline table. The pipeline already avoids it when `FrameRecord.bgr` is
   carried (adds ~0.006 ms per frame instead of a decode). Where it still runs,
   it is the second-largest host cost after template matching.

Not a bottleneck, measured: image decoding (50 ms PNG, ~0 ms for a streamed
frame), planning (sub-millisecond in the cycle breakdown).

---

## 5. Safety evidence

The capture work was held to the existing rules. Everything below is enforced in
code and covered by tests.

| Requirement                               | How it is enforced                                                                                                                                      | Test                                                                                                                                  |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| No input sent by the capture backend      | `--no-control`, `--no-window`, `--no-playback`, `--no-audio` always in the scrcpy argv                                                                  | `test_scrcpy_command_is_read_only_headless_and_uses_a_stdout_pipe`                                                                    |
| Frame size must match the calibrated size | decoded size ≠ expected → `ValueError("scrcpy resolution changed…")`, buffer closed                                                                     | `test_scrcpy_capture_rejects_changed_resolution`                                                                                      |
| Stale frames are refused                  | `FreshnessPolicy.check()` raises `StaleFrameError`; the tick records nothing and does not act                                                           | `test_stream_capture_refuses_a_stale_frame`, `test_freshness_policy_rejects_a_frame_older_than_the_limit`                             |
| Coordinates are proven before a tap       | `FrameMapper.map_point` raises `CoordinateError` on unknown sizes, out-of-frame points, or an aspect-ratio mismatch (cropping/letterboxing is unproven) | `tests/test_coordinate_mapping.py` (15 tests)                                                                                         |
| Mapping cannot bypass the guard           | mapped points still run through `SafetyGuard.check_point`, forbidden regions, and the drag-path intersection test                                       | `test_mapped_tap_is_still_checked_against_forbidden_regions`                                                                          |
| Unknown screen dimensions fail closed     | empty frame/display size → `CoordinateError` → `ExecutionResult(ok=False)`, no gesture                                                                  | `test_unknown_frame_size_refuses_instead_of_guessing`, `test_gesture_blocked_with_invalid_frame_dimensions`                           |
| Fallback is never silent                  | every switch increments `switches`, records `last_error`, and appears in `FrameRecord.meta["fallback"]` + the run's `capture_fallback` event            | `test_fallback_switches_once_and_reports_the_switch_on_every_frame`                                                                   |
| Shutdown cannot hang a consumer           | `LatestFrameBuffer.close()` wakes every waiter; `capture()` on an ended stream does not block                                                           | `test_close_wakes_a_blocked_consumer_instead_of_hanging_shutdown`                                                                     |
| No children left behind                   | `stop()` terminates then reaps both children; `alive()` is False afterwards                                                                             | `test_scrcpy_stop_is_idempotent_and_leaves_no_live_children`, `test_scrcpy_provider_decodes_a_real_h264_stream_without_a_v4l2_device` |

No confidence threshold was relaxed, no forbidden region was widened, and no
blind-tap fallback was added. `runtime.dry_run: true` and `kill_enabled=False`
are untouched.

---

## 6. Known limitations

1. **No live device measurement in this run.** The provider is proven to decode
   a real H.264 stream and hand pixels to the existing detector; it is **not**
   proven faster than ADB on the actual phone. The 20% p95 target is **NOT
   EVALUATED**.
2. **Emulated stream, not the phone's encoder.** The clip is H.264 at the
   calibrated size from ffmpeg's `libx264`; the phone uses Android MediaCodec.
   Bitrate, keyframe interval and startup cost will differ.
3. **Device capture age is unmeasurable** without clock synchronisation. Only
   host residence age is reported.
4. **`async_capture` is off by default** and untested against a live session;
   its benefit (overlapping a 0.6–0.9 s screencap with vision) is reasoned, not
   measured.
5. **Coordinate mapping is exercised with synthetic mappers**, not with a real
   downscaled scrcpy stream on the phone. `--max-size` is set so the frame is
   unscaled, which is why the identity path is the one a live run would use.
6. The vision optimization was verified on 5 real screenshots; a wider recording
   sweep (as done for threshold choices in this project) has not been re-run.

---

## 7. Reproduction

```bash
cd ~/Projects/undersea-restaurant-cooking-agent

# 0. Environment / provider readiness (free, no device needed for most of it)
.venv/bin/python main.py doctor          # includes info.capture: which providers are usable and why not

# 1. Host pipeline on stored frames (no device, no ticket)
.venv/bin/python tools/benchmark_capture.py --frames assets/fixtures/real --iterations 3

# 2. Live provider comparison, read-only (needs the phone on ADB)
.venv/bin/python tools/benchmark_capture.py --compare-providers --duration 30 \
    --json-out logs/bench/compare-$(date +%Y%m%d-%H%M%S).json

# 3. One provider at a time, longer run for tail latency
.venv/bin/python tools/benchmark_capture.py --provider adb_raw --duration 60 --json-out logs/bench/adb.json
.venv/bin/python tools/benchmark_capture.py --provider scrcpy  --duration 60 --json-out logs/bench/scrcpy.json

# 4. Tests
.venv/bin/python -m pytest -q
```

`tools/benchmark_capture.py` refuses to run with dimensions other than the
calibrated 1612x720, never taps, and reports `NOT MEASURED` as `null` (printed
as `NOT MEASURED`) rather than 0.

**Interpreting the output:** compare `capture_to_decision` p95 between
providers, not `capture` — the streaming provider's `capture` only measures the
wait for the next frame, while the polling provider's `capture` contains the
whole device cost. Read `cold_start_capture_ms` separately from the
distributions. Treat `frame_age` as host-side only.

### Troubleshooting stream failures

| Symptom                                        | Cause                                                | Fix                                                                                                            |
| ---------------------------------------------- | ---------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `scrcpy binary not found`                      | not installed / not on PATH                          | `sudo pacman -S scrcpy`                                                                                        |
| `ffmpeg binary not found`                      | not installed                                        | `sudo pacman -S ffmpeg`                                                                                        |
| `No format specified for "-"`                  | scrcpy < 5 behaviour change                          | the provider always passes `--record-format=mkv`; if you call scrcpy by hand, add it                           |
| `ffmpeg exited before the first decoded frame` | device not authorised, or `adb devices` not `device` | `adb devices -l`, re-authorise USB debugging                                                                   |
| `scrcpy resolution changed to WxH`             | `--max-size` downscaled the frame                    | keep `max-size ≥ max(profile width, profile height)`, or declare `meta["display_size"]` so mapping is provable |
| `frame age … exceeds freshness limit`          | stream stalled / phone slept                         | the agent refuses to act, by design; raise `capture.buffer.max_frame_age_seconds` only with evidence           |
| decoder emits 0 frames                         | someone added `-fflags +nobuffer`                    | remove it (measured: 0 bytes vs 626 MB on the same clip)                                                       |

---

## 8. Recommendation

**CONDITIONAL GO — keep `capture.backend: adb` as the default; enable `scrcpy`
only as an opt-in experiment until a device-attached benchmark is run.**

Rationale, stated as evidence rather than preference:

- The old scrcpy provider could not have worked on this host (no `v4l2loopback`,
  `/dev/video0` is the webcam) and contradicted its own test. The replacement
  decodes a real H.264 stream end to end and is covered by tests, so it is now
  _implementable_ rather than aspirational.
- Host-side, the pipeline decodes a 1612×720 stream at ~31 fps with ~0.007 ms
  frame handoff and no vision regression — so scrcpy is not obviously doomed on
  this laptop.
- **But** the number that decides the acceptance criterion
  (`capture_to_decision` p95 vs `adb_raw` on the real device) was not measured,
  because the phone was not attached and no live ticketed session was
  authorised. Declaring GO on that basis would be exactly the fabricated-success
  the project rules forbid.
- The independent win that _is_ measured — order detection 5.7–15.1% faster with
  byte-identical output — benefits every backend including the default, and is
  safe to keep.

To promote scrcpy to default, run §7 step 2 with the phone attached for ≥60 s
per provider, at least 5 alternating runs, and require ≥20% better
`capture_to_decision` p95 with no detection-accuracy change.
