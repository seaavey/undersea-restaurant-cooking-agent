# Passive benchmark over USB — reference Android device, 2026-11-25

**Read-only: zero taps, zero gestures, zero tickets.** Companion to
`wireless-device-benchmark.md`; same host, same tools, different transport.

Device: `10608373C6104128`, `usb:1-6`, awake and unlocked, battery 75 %, 34 °C,
`wm size` 720x1612, stream geometry **1600x720**.

## Results

| provider | run                | frames |  fps | capture p50 |       c2d p50 |   c2d p95 | vision p50 | dropped | cpu% | errors |
| -------- | ------------------ | -----: | ---: | ----------: | ------------: | --------: | ---------: | ------: | ---: | -----: |
| adb_raw  | 20 s               |     24 | 1.17 |    811.4 ms |  **854.1 ms** | 1007.1 ms |    43.3 ms |       0 | 15.6 |      0 |
| adb_raw  | 15 s               |     19 | 1.24 |    805.3 ms |  **846.9 ms** | 1009.3 ms |    47.2 ms |       0 | 16.9 |      0 |
| adb_raw  | 15 s               |     15 | 0.99 |    943.5 ms | **1029.7 ms** | 1251.7 ms |    86.2 ms |       0 | 15.1 |      0 |
| scrcpy   | 20 s               |     45 | 2.24 |     0.02 ms |       86.8 ms | 2109.9 ms |    85.7 ms |     439 | 47.5 |      0 |
| scrcpy   | 15 s               |     35 | 1.57 |     0.03 ms |       90.4 ms | 1529.3 ms |    90.0 ms |     427 | 37.7 |  **1** |
| scrcpy   | 15 s               |     29 | 1.86 |     0.03 ms |       74.3 ms | 1972.3 ms |    74.2 ms |     183 | 32.6 |      0 |
| scrcpy   | 20 s, screen awake |     53 | 2.61 |     0.05 ms |      148.3 ms | 2112.2 ms |   146.2 ms |     487 | 65.8 |      0 |

One scrcpy run recorded a single capture error. It is kept in the table rather
than dropped: the harness counts an error and keeps going unless three occur
consecutively, so one error here is most consistent with the screen having
entered its 60 s sleep mid-run (the failure mode documented below) rather than
with a flaky stream. It is not explained with certainty, and this table does not
claim it is.

USB ADB raw reproduces the 2026-11-23 USB session closely (c2d p50 854 ms here
vs 873.8 ms then), which is the check that the transport is healthy and these
numbers are comparable to that earlier session.

## The scrcpy p95 tail is a static screen, not a latency defect

Every scrcpy run shows a good median and a ~2 s p95. That looked like a serious
latency problem until the frame content was measured:

```
capture() calls=196   distinct frames=5
wait p50=8.5 ms   p95=887.9 ms   max=2060.5 ms
calls that waited >1s: 7
```

196 calls produced **5 distinct frames**, because the screen was static (Android
Settings → Display, verified by hash-identical screencaps one second apart).
scrcpy's encoder emits nothing while the picture does not change, so `capture()`
waits for a frame that is not coming. The wait is the freshness/latest-frame
design working as intended, not the decoder being slow — `frame_age` during
those runs was p50 5.8 ms / p95 50.4 ms, so frames that _did_ arrive were fresh.

This is why a static-screen benchmark cannot be used to judge gameplay latency.
On a gameplay screen the picture changes every frame and the tail does not
arise. **The honest summary is: USB c2d p50 ~75–148 ms on scrcpy against
~850–1030 ms on adb_raw, and p95 for scrcpy is not measurable on a static
screen.**

## Verdict for USB

Same conclusion as wireless, with the gap narrowed: **scrcpy remains the right
backend.** c2d p50 is ~6–13× better than adb_raw over USB (75–148 ms vs 846–1030
ms), versus 27–58× on wireless where ADB suffers the extra TLS hop. adb_raw p50
barely changed between transports (854 ms USB vs 2350 ms wireless), so USB
mainly helps the fallback path.

CPU remains the cost: 32–66 % of one core on scrcpy versus 15–17 % on adb_raw.

## A defect this session found and fixed

While chasing the tail, the real problem surfaced: **the device screen sleeps
after 60 s and a sleeping display yields a valid all-black screencap** (mean 0.0
/ max 0, versus 117 / 255 awake). Nothing raises; detection simply finds
nothing. `screen_off_timeout` is 60000 ms and `stay_on_while_plugged_in` is 0,
and no code in the tree handled either.

Fixed in the same session: `ScreenOffError` plus `raise_if_blank`, wired into
the ADB raw path and the scrcpy decoder, with 13 tests. See the commit for the
measurements.

## What was NOT measured

- **No gameplay.** No round started, no ticket spent, no order served. Every run
  above observed the Android Settings screen or the launcher, never the
  minigame.
- **scrcpy p95 on a live gameplay screen** — the one number that matters most
  for responsiveness and cannot be obtained from a static screen.
- **Frame freshness device-side** — host-side only, no clock sync with the
  phone.
- **VA-API** was not exercised; decode is software ffmpeg → rawvideo.
