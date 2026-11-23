# AGENTS.md

Instructions for any agent (or developer) working in this repo. Read this before
your first edit. `CONTEXT.md` holds the measured facts about the game and the
device; this file holds the rules for **changing** the code without breaking the
project's one promise: nothing about the game is invented.

---

## The rule that outranks everything else

**No game mechanic, coordinate, recipe, or station state may be written down
unless a recorded frame, a real measurement, or the user supplied it.**

If you cannot point at evidence, the correct output is `insufficient_evidence` /
`UNVERIFIED`, not a plausible number. A wrong constant that "looks about right"
is worse than a missing one, because every later test builds on it.

Corollary: never tighten a claim to make a feature work. When the pixels refuse
to prove `ready`, ship `occupied` and say so.

---

## Hard safety constraints

These are policy, not suggestions. Changing one requires the user's explicit
instruction in the current session.

1. **`--live` is off unless the user says otherwise in this session.**
   `runtime.dry_run: true` in `config.yaml` is the default. Do not flip it.
2. **Never force-close the game.** `kill_enabled=False`. `force_stop()` must
   keep logging `"force-stop refused (kill disabled by policy)"`. A killed
   session still burns a ticket (see `CONTEXT.md` §8).
3. **Never tap inside the minigame.** The only sanctioned in-game tap is the
   lobby "Mulai" button via `core/entry_gate.py`.
4. **Never tap purchase / top-up / diamond / confirm UI.** `SafetyGuard` in
   `core/action_executor.py` and `safety.forbidden_templates` in `config.yaml`
   must stay enforced.
5. **Ask before anything that costs a ticket** — a live session, a recording
   that requires entering the minigame, an autoplay attempt.
6. **Do not merge PRs, do not push to `main`.** Work on
   `impl/undersea-agent-core`; PR #2 is for review.
7. **Never read, print, or commit secrets.** `.env` and `.env.*` are gitignored;
   keep it that way.

If a task seems to require breaking one of these, stop and ask.

---

## Two truths that look like bugs

Both are deliberate. Do not "fix" them.

- **`EntryGate` returns `entry_confirmed` in dry-run without tapping anything**
  (`core/entry_gate.py:126`, `detail="dry run: no input sent"`). The status
  reflects _detection_, not a landed tap. In dry-run it is never proof the
  minigame was entered — verify by looking at the frames.
- **`core/fryer_state.py` never emits `cooking` or `ready`,** and
  `core/countdown.py` is wired to nothing. Basket pixels are flat through the
  whole cook and colour settles 0.4–0.8 s after drop-in, so neither states nor a
  cook timer are measurable. `docs/state_evidence_fryer.md` has the raw numbers.

---

## Environment

```bash
cd ~/Projects/mlbb-cooking-agent
.venv/bin/python -m pytest -q        # baseline: 232 passed, 1 skipped
.venv/bin/python main.py doctor
```

- Always `.venv/bin/python`. `python` on PATH has no numpy.
- ffmpeg n9 removed `-vsync`; `tools/extract_frames.py --every` is broken by
  that — use `--fps`.
- `pkill -f <pattern>` matches the invoking shell. Verify with a separate check.
- Device: itel P661N, `10608373C6104128`, 1612x720 landscape at runtime. It
  drops off ADB when scrcpy restarts the server (`adb reconnect`).
- Preferred search tool: `rg`, not `grep`.

---

## Workflow

1. Read `CONTEXT.md` first, then the module you are touching. `docs/wiki/` has a
   page per topic.
2. Change the smallest thing that fixes the root cause, in the existing style.
   No drive-by refactors, no renames, no reformatting.
3. Add or update a test that would fail without your change. Real-frame fixtures
   live in `assets/fixtures/real/`; fakes live in the tests themselves.
4. Run the full suite: `.venv/bin/python -m pytest -q`. Green on the tree you
   are about to commit — not on a tree from two edits ago.
5. Report what changed, what you measured, and what you could not verify. Never
   narrate a claim you did not run.

### When you have a recording and no device

Prefer offline work: `tools/replay_session.py` replays a `frames.jsonl`
deterministically, `tools/harvest_stations.py` audits stations, and
`tools/track_behavior.py` gives an activity timeline. All three are free — no
ticket, no ADB tap. See `CONTEXT.md` §10.

---

## Testing conventions

- One behaviour per test, named after the behaviour, not the function.
- Real-frame tests must assert against numbers a human verified visually first.
  If the fixture file is missing, say so — do not silently delete the test.
- A test that fails after your change is either a real regression or a test that
  encoded the old behaviour. Decide which, and write the reason in the commit.

---

## Perception conventions (the bugs that keep recurring)

- Take resolution from `img.shape`, never from `wm size`.
- Template **file names are not labels** — only sidecar JSON `name` fields with
  a semantic prefix (`order:`, `station:`, `product:`, `customer`) count.
- `detect_any(names=...)` matches exactly; a loose prefix once ran `station:*`
  templates for a `product:*` query.
- Card→icon mapping uses `dx > card_width` with a y-band, not `0.75 x width`:
  one card spans two columns of the customer strip.
- `canonical_item()` strips `_row2` before alias lookup — `fries_row2` is a
  harvest artefact, not a dish.
- Baselines for fill/occupancy must come from a frame the recording proves is
  the state you mean, one baseline per region.
- Multiscale duplicates: dedupe by centre distance ≤ 0.45 x min box side; IoU is
  useless across scales.
- `screen_capture.py` must never import `order_detector` (import cycle).
- Temporal measurements require real presentation timestamps.
  `tools/record_session.py` uses video PTS for exactly this reason.

---

## Git

Conventional commits, scoped to the subsystem:

```
fix(vision): map order icons to the card they are drawn on
feat(vision): read fryer occupancy from a real cooking session
feat(tools): audit station candidates from an existing recording
fix(safety): require confirmed entry and calibrated tap bounds
```

- One concern per commit. A detector fix and a harvest tool are two commits.
- Commit message states the evidence, not the intent ("10 transitions, all
  matching ground truth", not "improved detector").
- Do not commit: `logs/` (gitignored anyway), `.env`, `SESSION.md` (the user's
  handoff file), or any video/large artefact.
- Do not commit or push unless asked.

---

## What to build next (in order)

1. Prove `product:*` — a template for the cooked item appearing where food is
   lifted. This is the only thing that can make fryer `ready` real.
2. Oven state — needs one session where the oven is loaded _after_ recording
   starts, so an entry/exit transition gets captured.
3. One validated recipe from a manual demonstration (`validated: true`), which
   is what unblocks the scheduler.
4. Only then a single bounded live cooking attempt, with the user's approval.

Grill and soda dispenser stay `uncalibrated` until a camera view exists without
clipping or occlusion. Do not extrapolate their boxes.
