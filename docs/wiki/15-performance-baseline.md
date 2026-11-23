# Performance baseline: stored-frame detection pipeline

## Measurement

Command run on this machine:

```sh
source .venv/bin/activate && python tools/benchmark_capture.py --frames logs/frames/long_all --iterations 3
```

Actual output (1612x720 stored frames, Intel i5-6200U / 7.2 GiB):

```text
Offline stored frames (not live capture)
frames=34 iterations=3 recipes=1 (usable=0)
Stage | p50 (ms) | p95 (ms) | mean (ms) | max (ms)
-|-|-|-|-
decode_png | 35.233 | 36.107 | 34.191 | 36.204
order_detect | 137.920 | 189.778 | 156.018 | 195.540
diff_score | 75.397 | 98.526 | 83.890 | 101.096
synthetic_cycle | 164.237 | 211.580 | 181.172 | 216.840
End-to-end cycle rate: 2.196 cycles/s
```

This is an **offline decode + detection + planning benchmark on stored PNGs**.
It does not perform ADB capture and issues no taps, so it is not a live capture
rate.

## Two real defects this benchmark exposed

The first run of this tool reported `order_detect` at **7174 ms** and a cycle
rate of **0.070 cycles/s** — slower than the recorded 1.3 fps live baseline.
Both causes were real bugs, not measurement noise:

1. `VisionEngine.detect_any(img, names=[])` fell through
   `names or library.names()` and scanned the **whole frame with all 16
   templates**. The shortage sweep called it with an empty prefix list on every
   frame.
2. `vision.profile_path` pointed at the uncalibrated
   `assets/profiles/default.yaml`, whose empty ROIs make every region lookup the
   full frame.

With `names=[]` returning nothing and the profile pointing at the measured
`itel_p661n_1612x720.yaml`, detection went from **~1378 ms to ~127 ms** for the
same detections (verified unchanged on the 34-frame set: 17 customer slots with
burger, fries-family and pizza identities). A constant-template NaN guard in
`match_template` was also collapsed into the single threshold mask.

Remaining costs are honest: `diff_score` (~75 ms) decodes and downscales two
full frames per call, and `decode_png` (~34 ms) is inherent to PNG.

## Comparison with the recorded live baseline

`CONTEXT.md` records **101 frames in 73.8 s (real 1.3 fps)** from
`logs/capture/rec_long.log`, with screencap latency 0.4–1.3 s. That figure is a
live capture baseline; the numbers above exclude phone/ADB transfer and are not
directly comparable.

Live ADB capture could not be measured here: `adb devices` reported no attached
device. `python tools/benchmark_capture.py --adb` prints
`ADB benchmark unavailable: no device` and exits **2** rather than inventing a
number.

## Reproduction

```sh
python tools/benchmark_capture.py --frames <dir> --iterations N
python tools/benchmark_capture.py --adb --iterations N     # needs a ready device
```

`--json-out <path>` writes a machine-readable report. The `--adb` path refuses
cleanly (exit 2) with no device attached.
