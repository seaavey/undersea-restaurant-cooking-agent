# MLBB Undersea Restaurant Cooking Agent

Research-backed Python/ADB + OpenCV prototype for the MLBB × SpongeBob minigame.

**Status: research and detection prototype — not a working autonomous cooking bot.** The repository reports 64 passing tests and one skipped test from its initial commit, but the full cooking flow has not been verified.

## Current capabilities

- Android screenshots, taps, swipes, lobby entry, ticket-safe passive recording.
- Six order icon templates and order-card urgency meter in real device frames.
- Offline analysis/replay tools and optional Jev decision adapter (off by default).

## Not ready yet

- Station templates and calibrated gesture endpoints are missing.
- There is no locally validated recipe.
- Serving is likely drag-to-customer, but no verified manual demonstration is recorded.
- Current screenshot capture is about 1.3 FPS.
- `JevClient` and `DecisionEngine` require provider contract and candidate-ID tests.

## Research

Read [`CONTEXT.md`](CONTEXT.md), [wiki roadmap](docs/wiki/09-roadmap-and-gaps.md), [2026 gameplay research](docs/wiki/11-2026-gameplay-knowledge.md) and [structured knowledge YAML](assets/knowledge/undersea_restaurant_2026.yaml). External claims **must not** silently become executable recipes.

## Setup on Arch Linux

```bash
sudo pacman -S android-tools scrcpy ffmpeg python
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
adb devices
python main.py doctor
```

For controlled observation, use `python main.py record --seconds 60` after connecting and authorizing the device. The default run uses dry-run mode; keep this setting until a recipe and gestures are validated.

## Tests

```bash
python -m pytest tests/ -q
```

These tests exercise core logic and saved fixtures; they are **not** proof that a live restaurant round can be completed autonomously.

## Safety

Do not automatically start extra rounds, consume tickets, perform purchases, or modify the game. Unofficial game automation can lead to account sanctions.
