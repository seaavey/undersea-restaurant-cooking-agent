# MLBB Undersea Restaurant Cooking Agent

A Python and OpenCV research prototype for observing the MLBB Undersea Restaurant minigame on Android and evaluating screenshot-driven automation.

> [!WARNING]
> Live gameplay can spend tickets. Dry-run is the default. Do not enable live actions without explicit approval; treat unverified game states as `UNVERIFIED`.

![Recorded Undersea Restaurant kitchen frame](assets/reference/real_session/frame_kitchen_empty.png)

## Quick start

The project is measured on Arch Linux with Python 3.14 and an itel P661N running Android 13. Other devices and host setups may need calibration.

You need Python, Android Platform Tools (`adb`), and an authorized Android device for device checks.

```bash
git clone https://github.com/seaavey/mlbb-cooking-agent.git
cd mlbb-cooking-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
adb devices -l
.venv/bin/python main.py doctor
```

`doctor` reports environment and device preflight results. To inspect a session without sending gestures, run:

```bash
.venv/bin/python main.py run --dry-run
```

## What it does

- Captures Android screens through ADB, with an optional read-only scrcpy video capture provider.
- Reads order cards and urgency meters, and analyzes kitchen and station imagery from calibrated regions.
- Provides offline recording replay and station-analysis tools for evidence-based development.
- Includes a deterministic scheduler, action verification, and an optional decision-advisor integration.

Some station and product states still need direct evidence. The fryer detector deliberately reports `idle` or `occupied`; it does not infer `cooking` or `ready`. Grill and soda remain uncalibrated. See the [fryer evidence](docs/state_evidence_fryer.md), [product evidence](docs/state_evidence_products.md), and [roadmap](docs/wiki/09-roadmap-and-gaps.md).

## Safety

The checked-in configuration uses `runtime.dry_run: true`. Ticket spending is disabled by default, purchase and payment UI is blocked, and force-stopping the game is disabled. A dry-run result reports detection; it does not prove that the game was entered. Review [AGENTS.md](AGENTS.md) before changing safety behavior.

> [!CAUTION]
> This is an unofficial script, not an official MLBB product. It does not guarantee account safety; using it may result in account restrictions or a ban. Use it at your own risk. The author is not responsible for consequences resulting from its use.

## Documentation

- [Device and ADB setup](docs/wiki/01-device-and-adb.md)
- [Vision and templates](docs/wiki/02-vision-and-templates.md)
- [Stations and recipes](docs/wiki/04-stations-and-recipes.md)
- [Recording and offline analysis](docs/wiki/06-recording-and-analysis.md)
- [Performance measurements](docs/performance/real-device-validation.md)

## Tests

Run the offline regression suite with:

```bash
.venv/bin/python -m pytest -q
```

Saved-frame and unit tests do not establish that an autonomous live round is safe or complete.
