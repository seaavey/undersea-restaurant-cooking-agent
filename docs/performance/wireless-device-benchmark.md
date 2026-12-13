# Passive device benchmark — reference Android device over ADB **wireless**

Measured 2026-11-25, 12:5x–13:0x WIB. **Read-only: zero taps, zero gestures,
zero tickets.** Every number below came from `tools/benchmark_capture.py` on
this run.

## Difference from the 2026-11-23 USB session — read this first

This session ran over **wireless debugging**
(`adb-10608373C6104128-BhnWQJ._adb-tls-connect._tcp`, TLS), not USB, because the
device's owner was avoiding USB heat. That is not a detail: the ADB transport
cost changes by an order of magnitude, so **no ADB number here is comparable to
the USB figures** in `real-device-validation.md`.

|                     | USB (2026-11-23) | wireless (this run) | change           |
| ------------------- | ---------------: | ------------------: | ---------------- |
| ADB raw capture p50 |         753.8 ms |    **2303–2796 ms** | ~3–4× worse      |
| ADB raw c2d p50     |         873.8 ms |    **2350–2860 ms** | ~2.7–3.3× worse  |
| scrcpy c2d p50      |         162.6 ms |        **49–88 ms** | see caveat below |

The scrcpy improvement over its own USB figure is **not** an improvement in
streaming: the USB run measured a static lobby with a busier host, and this
run's best sample came from a low-activity screen. Treat the scrcpy absolute
numbers as "this run, this content", and the ADB-vs-scrcpy _ratio_ as the robust
finding.

## Device

| item            | value                                               | how                                       |
| --------------- | --------------------------------------------------- | ----------------------------------------- |
| model           | reference Android device (`reference device-GL`)                             | `getprop ro.product.model`                |
| serial          | `adb-10608373C6104128-BhnWQJ._adb-tls-connect._tcp` | `adb devices -l` (TLS wireless)           |
| `wm size`       | 720x1612 portrait                                   | `adb shell wm size`                       |
| density         | 320                                                 | `wm density`                              |
| battery / temp  | 91 %, 35.0 °C                                       | `dumpsys battery`                         |
| stream geometry | **1600x720**                                        | ffmpeg stderr, confirmed by decoded shape |
| scrcpy / ffmpeg | 5.0.1 / n9.0.2                                      | `--version`                               |
| host            | i5-6200U, 4 threads, 7354 MB                        | runtime env                               |

The 1600x720 stream is the documented MediaCodec width-alignment (1612 → 1600).
The calibrated grid is 1612x720, so `FrameMapper` is in play — unchanged
behaviour.

## Results (alternating order: png, scrcpy, raw, scrcpy)

| provider             | frames |       fps | capture p50 |     c2d p50 |     c2d p95 | vision p50 |  cpu% | errors |
| -------------------- | -----: | --------: | ----------: | ----------: | ----------: | ---------: | ----: | -----: |
| adb_png              |     15 |      1.20 |    597.8 ms |    719.1 ms |   1333.0 ms |    47.3 ms |  11.8 |      0 |
| adb_raw              |      6 |      0.44 |   2303.4 ms |   2350.4 ms |   2888.6 ms |    45.8 ms |   6.5 |      0 |
| adb_raw (first run)  |      7 |      0.35 |   2795.7 ms |   2859.9 ms |   3674.5 ms |    48.0 ms |   6.4 |      0 |
| scrcpy (run A)       |     67 |      5.58 |     0.03 ms |     57.6 ms |    929.6 ms |    55.4 ms |  95.2 |      0 |
| scrcpy (run B)       |    137 |     11.38 |     0.03 ms |     87.8 ms |    103.5 ms |    87.7 ms | 245.1 |      0 |
| scrcpy (soak, 40 s)  |    646 | **16.15** |     0.02 ms | **49.1 ms** | **93.2 ms** |    47.8 ms | 136.3 |      0 |
| scrcpy (retry, 15 s) |    102 |      6.78 |     0.03 ms |     77.1 ms |    607.8 ms |    74.3 ms | 132.7 |      0 |

`capture` is not comparable across providers: for ADB it contains the whole
device cost (screencap + TLS + PNG decode); for scrcpy the device work happens
on the decoder thread, so it only measures the wait for the next published
frame. **`c2d` is the comparable number.**

### Verdict on capture configuration for this hardware

**scrcpy wins decisively and should stay the configured backend on wireless
too.** Capture-to-decision p50 is 27–58× better than ADB raw (49–88 ms vs
2303–2860 ms), and ADB raw cannot keep up with a 180 s round at 0.35–0.44 fps.
The cost is CPU: 95–245 % of one core versus 6.5 %, because H.264 decode runs on
this host. On a 4-thread i5-6200U that is the binding constraint, not latency.

`adb_png` sits between them and is strictly dominated when scrcpy is available.

## Resource stability (40 s passive scrcpy soak, sampled every 4 s)

| t     |      RSS | fds | threads | children |    cpu |
| ----- | -------: | --: | ------: | -------: | -----: |
| +14 s | 81.9 MiB |   6 |      10 |        2 | 82.5 % |
| +18 s | 83.9 MiB |   6 |      10 |        2 | 85.3 % |
| +22 s | 78.9 MiB |   6 |      10 |        2 | 86.7 % |
| +26 s | 80.3 MiB |   6 |      10 |        2 | 88.9 % |
| +30 s | 80.9 MiB |   6 |      10 |        2 | 89.7 % |
| +34 s | 82.3 MiB |   6 |      10 |        2 | 85.1 % |
| +38 s | 79.4 MiB |   6 |      10 |        2 | 87.0 % |

RSS oscillates 78.9–83.9 MiB with **no upward trend**; fds, threads and children
are flat. After exit: `pgrep scrcpy` and `pgrep ffmpeg` both empty — no orphaned
decoder, and the device stayed reachable (`adb get-state` → `device`).

## The "intermittent scrcpy startup" is a start/stop stress artifact, not a production path

The investigation went through three hypotheses. Two were wrong, and recording
them matters more than the conclusion, because both were plausible.

| hypothesis                                                | test                                                                 | result                                                                                                                      |
| --------------------------------------------------------- | -------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| ffmpeg opens the FIFO before scrcpy writes (a race)       | shell-level reproduction, identical argv, 0 s and 0.3 s ffmpeg delay | **6/6 pass** — refuted                                                                                                      |
| the device needs time to release its encoder (rate limit) | gap sweep 0.5 / 3 / 6 s                                              | first sweep looked monotonic (0/5, 2/5, 5/5); the **confirmation sweep gave 16/16 at every gap, including 0.5 s** — refuted |
| the screen was locked and off                             | `dumpsys power`, `dumpsys window`                                    | **true at that moment** (`isKeyguardShowing=true`, `mScreenState=OFF`) and explains those failures, but **not all of them** |

What actually correlates is **repeated start/stop within one process**. Trial
loops that start and stop capture eight times back to back fail partway through
(5 OK, then 3 FAIL), while a single start per process succeeded **16/16** across
the gap sweep.

The decisive point is that this is not the production pattern: **capture starts
once per session.** `_configured_capture` calls `capture.start()` a single time
and every round in that session reuses the same stream — nothing in `cmd_play`
or `cmd_run` restarts capture between rounds. The failure mode was created by
the benchmark loop, not exposed by the product.

**Conclusion: no defect found, and deliberately no retry added.** A retry would
have made the benchmark pass and taught nothing. The claim is narrower than the
one made earlier in this session: scrcpy cannot start against a locked,
screen-off device (confirmed), and rapid programmatic restarts inside one
process can fail where a once-per-session start does not (measured, mechanism
unidentified — labelled as such rather than guessed).

Three of my own readings were wrong along the way and are corrected here rather
than quietly dropped:

- `_scrcpy_returncode()` returning `None` means only that scrcpy was alive, not
  that ffmpeg had died — both processes can live while ffmpeg waits on a FIFO
  nobody writes.
- an empty `_ffmpeg_stderr_log` proves nothing: a drain thread fills it, and
  `tools/probe_ffmpeg_geometry.py`, which reads the pipe synchronously, matched
  geometry on every successful cycle at 1.64–1.94 s.
- the first gap sweep looked like a rate limit and was not reproducible on
  confirmation.

If a future change starts capture per round, this is the failure to expect.
`tools/probe_startup_ratelimit.py` reproduces the sweep, and
`tools/probe_scrcpy_startup.py` reproduces the start/stop loop.

## What was NOT measured

- **No gameplay.** No round was started, no ticket spent, no order served.
  Nothing here says the agent can cook.
- **Frame freshness on the device** is host-side only; there is no clock sync
  with the phone, so true capture age is unmeasured (unchanged limitation).
- **USB comparison** was not re-run, so the wireless/USB ratio comes from the
  2026-11-23 numbers taken on a different host load.
- **VA-API hardware decode** was not exercised: scrcpy's own window reported
  `Video decoding: vaapi`, but this pipeline decodes with software ffmpeg →
  rawvideo, so the measured CPU is software-decode CPU.
