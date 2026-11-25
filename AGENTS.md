# Repository Guidelines

## Project Structure

- `main.py` is the command-line entry point; reusable runtime logic lives in
  `core/`.
- `tools/` contains calibration, recording, replay, and evidence-analysis
  utilities.
- `tests/` holds the offline pytest suite. `assets/` contains templates,
  profiles, recipes, knowledge files, and frame fixtures; `docs/` records setup
  and validation evidence.

## Development Commands

Use the project virtual environment and install dependencies with
`.venv/bin/pip install -r requirements.txt`. Run the offline suite with
`.venv/bin/python -m pytest tests/ -q`; CI also compiles `core/`, `tools/`,
`tests/`, and `main.py` on Python 3.12 and 3.14.
`.venv/bin/python main.py doctor` checks the environment and device preflight.
Use `.venv/bin/python main.py run --dry-run` or
`.venv/bin/python main.py replay <recording>` for non-live inspection. Live runs
can spend game tickets; keep dry-run as the default and get explicit user
approval before any ticket-consuming action.

## Coding Style

Follow the existing Python style: four-space indentation, `snake_case` modules
and functions, and clear type annotations where used nearby. Keep changes scoped
to the relevant module. Treat `config.yaml` and YAML under `assets/` as
hand-maintained data. Ground game mechanics, coordinates, and station states in
recorded frames, measurements, or user-provided evidence; report unsupported
states as `UNVERIFIED` rather than guessing.

## Testing

Name tests `tests/test_<behavior>.py` and focus each test on an observable
behavior. Use synthetic frames for controlled cases and checked-in real frames
for measured behavior; label synthetic evidence clearly. Run
`.venv/bin/python -m pytest tests/ -q` before submitting. Offline tests do not
establish that live gameplay is safe or complete.

## Commits and Pull Requests

Use the established Conventional Commit format with a subsystem scope, such as
`fix(vision): correct order icon mapping` or
`docs(perf): record device validation`. Keep each commit focused. Pull requests
should summarize the behavior change, list validation commands and results, and
link relevant evidence or fixtures for perception changes. State explicitly when
behavior has not been verified on a device.

## Safety and Configuration

Keep `runtime.dry_run: true`, preserve purchase and payment UI guards, and never
force-stop the game. Ask for explicit approval before an action that may spend a
ticket. Keep credentials in the ignored `.env` file; commit only safe example
configuration such as `.env.example`, and do not add logs or large recordings.
