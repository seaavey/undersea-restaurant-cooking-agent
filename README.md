# MLBB Undersea Restaurant Cooking Agent

A Python and OpenCV research prototype for observing the MLBB Undersea
Restaurant minigame on Android and evaluating screenshot-driven automation.

> [!WARNING]
> Live gameplay can spend tickets. Dry-run is the default. Do not enable live
> actions without explicit approval; treat unverified game states as
> `UNVERIFIED`.

![Recorded Undersea Restaurant kitchen frame](assets/reference/real_session/frame_kitchen_empty.png)

## What it does

- Captures Android screens through ADB, with an optional read-only scrcpy video
  capture provider.
- Reads order cards and urgency meters, and analyzes kitchen and station
  imagery from calibrated regions.
- Provides offline recording replay and station-analysis tools for
  evidence-based development.
- Includes a deterministic scheduler, action verification, and an optional
  decision-advisor integration.

Some station and product states still need direct evidence. The fryer detector
deliberately reports `idle` or `occupied`; it does not infer `cooking` or
`ready`. Grill and soda remain uncalibrated. See the
[fryer evidence](docs/state_evidence_fryer.md),
[product evidence](docs/state_evidence_products.md), and
[roadmap](docs/wiki/09-roadmap-and-gaps.md).

## Status and limitations

This is a research prototype, not a finished product. The offline suite is
green, but that does not prove that autonomous live gameplay is safe or
complete. Measured behavior, open gaps, and their evidence live in
[docs/](docs/).

## Architecture

```text
main.py                    CLI entry point (run / play / navigate / doctor / ...)
core/                      Reusable runtime
  screen_capture.py        ADB (PNG / raw RGBA) and read-only scrcpy providers
  vision_engine.py         Template library + matching (scaled, memoized)
  order_detector.py        Order cards, quantities, stations, debounce
  state_machine.py         Observe -> decide -> act loop
  cooking_scheduler.py     Deterministic planner and scheduler
  action_executor.py       Guarded gestures + verification
  ticket_guard.py          Ticket balance / round cost; never force-stops
  action_journal.py        Durable pre-dispatch journal of irreversible gestures
  game_navigator.py        Lobby -> Undersea entry -> gameplay state machine
  session_orchestrator.py  Multi-round orchestration
  round_clock.py           Round clock read from the game's banner bar
assets/                    Templates, profiles, recipes, knowledge, fixtures
tools/                     Calibration, recording, replay, evidence utilities
tests/                     Offline pytest suite (no device required)
config.yaml                Policy knobs; coordinates live in assets/profiles/
```

## Requirements

- Python 3.12 or 3.14 (the CI matrix).
- Android Platform Tools (`adb`) and an authorized Android device for device
  checks.
- Optional: `scrcpy` and `ffmpeg` for the streaming capture backend.

The project is developed on Arch Linux. Other host setups and devices may need
calibration.

## Installation

```bash
git clone https://github.com/seaavey/undersea-restaurant-cooking-agent.git
cd undersea-restaurant-cooking-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Android and ADB setup

1. Enable Developer options and USB debugging on the phone.
2. Connect it and authorize the host:
   ```bash
   adb devices -l
   ```
3. Check the environment and device preflight:
   ```bash
   .venv/bin/python main.py doctor
   ```

The device guide is
[docs/wiki/01-device-and-adb.md](docs/wiki/01-device-and-adb.md).

## Configuration

`config.yaml` holds policy knobs; game-specific coordinates live in
`assets/profiles/` and are produced by calibration. `runtime.dry_run: true` is
the checked-in default. Optional API keys go in a local `.env` file (see
`.env.example`); `.env` is gitignored.

## Usage

```bash
.venv/bin/python main.py doctor              # environment + device preflight
.venv/bin/python main.py run --dry-run       # decide and log, never tap
.venv/bin/python main.py replay <recording>  # offline replay
.venv/bin/python main.py --help              # every command
```

Live commands (`run --live`, `navigate --live`, `play --live`) ask for
confirmation first. Starting a round needs an additional explicit
`--tap-mulai`, because it spends a ticket.

## Testing

```bash
.venv/bin/python -m pytest tests/ -q
```

Offline tests use synthetic frames and checked-in real frames. Tests that need
local, gitignored captures are skipped when those files are absent.

## Safety

The checked-in configuration uses `runtime.dry_run: true`. Ticket spending is
disabled by default, purchase and payment UI is blocked, and force-stopping the
game is disabled. A dry-run result reports detection; it does not prove that
the game was entered. Review [AGENTS.md](AGENTS.md) before changing safety
behavior.

> [!CAUTION]
> This is an unofficial script, not an official MLBB product. It does not
> guarantee account safety; using it may result in account restrictions or a
> ban. Use it at your own risk. The author is not responsible for consequences
> resulting from its use.

## Documentation

- [Device and ADB setup](docs/wiki/01-device-and-adb.md)
- [Vision and templates](docs/wiki/02-vision-and-templates.md)
- [Stations and recipes](docs/wiki/04-stations-and-recipes.md)
- [Recording and offline analysis](docs/wiki/06-recording-and-analysis.md)
- [Performance measurements](docs/performance/real-device-validation.md)

## Roadmap

Open gaps (station states, round-clock confidence, device coverage) are
tracked in [docs/wiki/09-roadmap-and-gaps.md](docs/wiki/09-roadmap-and-gaps.md).

## Contributing

Use the project virtual environment, run the offline suite before submitting,
and follow [AGENTS.md](AGENTS.md) for style, commit format, and safety rules.

## License

[MIT](LICENSE). This is an unofficial project with no affiliation with or
endorsement from Moonton.
