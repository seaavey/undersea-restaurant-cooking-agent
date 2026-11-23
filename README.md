# MLBB Undersea Restaurant Cooking Agent

Research-backed Python/ADB + OpenCV prototype for the MLBB × SpongeBob minigame.

**Status.** Bounded autonomous rounds ran on the itel P661N on November 23.
The game results panel reported 40 items in the first completed round and 45 in
the second. Unattended gameplay and the current crash recovery changes remain
unverified on hardware. See the [v2 device report](docs/performance/gameplay-reliability-v2.md)
and [v3 offline report](docs/performance/gameplay-reliability-v3.md).

## Current capabilities

- Android screenshots, taps, swipes, lobby entry, ticket-safe passive recording.
- Six order icon templates and order-card urgency meter in real device frames.
- Three interchangeable capture providers: ADB PNG, ADB raw (default) and an
  opt-in persistent scrcpy H.264 stream decoded off-thread — see
  [`docs/performance/scrcpy-benchmark.md`](docs/performance/scrcpy-benchmark.md).
- Offline analysis/replay tools and optional Jev decision adapter (off by
  default).
- Per-stage latency instrumentation (capture / vision / plan / dispatch /
  verify) with p50-p99 reporting, exposed by `tools/benchmark_capture.py`.

## Capture providers

`capture.backend` in `config.yaml`:

| value           | path                                               | status                                 |
| --------------- | -------------------------------------------------- | -------------------------------------- |
| `adb` (default) | raw screencap when `raw_screencap: true`, else PNG | proven on device                       |
| `adb_raw`       | force the uncompressed RGBA screencap              | proven on device                       |
| `adb_png`       | force the PNG screencap                            | proven on device                       |
| `scrcpy`        | persistent H.264 → ffmpeg → BGR, latest-frame-only | **measured on device: GO for capture** |

The scrcpy provider is read-only (`--no-control` always), decodes in a
background thread into a one-frame buffer, rejects frames that violate the
freshness policy, and maps coordinates when the stream is not the calibrated
size. On the itel P661N it measured **c2d p50 163 ms / p95 244 ms** against
**874 / 1001 ms** for `adb_raw` (5 alternating 60 s runs each) at the cost of
**173% vs 37%** of one core. Full evidence:
`docs/performance/real-device-validation.md`.

Note: this device streams **1600x720**, not 1612x720 (MediaCodec aligns width to
16). The provider reads the real geometry from ffmpeg and declares
`meta["display_size"]`, so taps are mapped rather than assumed.

```bash
# opt in for one run
.venv/bin/python tools/benchmark_capture.py --provider scrcpy --duration 30
# switch the agent to it (then back to `adb` to revert)
sed -i 's/^  backend: adb/  backend: scrcpy/' config.yaml
```

## Evidence and limits

- The repository contains six validated recipes and calibrated endpoints for
  the recorded layout. Other layouts and unsupported station states need
  their own evidence.
- Semantic checks classify a matching card count decrease as probable
  delivery. The results-panel total remains a separate game-reported metric.
- Jev candidate IDs are tested offline. Provider behavior depends on the
  configured service and current session.
- Uncertain ticket gestures and damaged journal records block live input.
  Dry-run remains available for observation and investigation. Keep the
  configured log directory across restarts.

## Research

Read [`CONTEXT.md`](CONTEXT.md),
[wiki roadmap](docs/wiki/09-roadmap-and-gaps.md),
[2026 gameplay research](docs/wiki/11-2026-gameplay-knowledge.md) and
[structured knowledge YAML](assets/knowledge/undersea_restaurant_2026.yaml).
External claims **must not** silently become executable recipes.

## Setup on Arch Linux

```bash
sudo pacman -S android-tools scrcpy ffmpeg python
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
adb devices
python main.py doctor
```

For controlled observation, use `python main.py record --seconds 60` after
connecting and authorizing the device. The default run uses dry-run mode. Live gestures and ticket use require authorization.

## Tests

```bash
python -m pytest tests/ -q
```

These tests exercise core logic and saved fixtures; they are **not** proof that
a live restaurant round can be completed autonomously.

## Safety

Do not automatically start extra rounds, consume tickets, perform purchases, or
modify the game. Unofficial game automation can lead to account sanctions.
