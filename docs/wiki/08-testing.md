# Testing

## Run the suite

```bash
cd ~/Projects/undersea-restaurant-cooking-agent
.venv/bin/python -m pytest tests/ -q
# → 64 passed, 1 skipped
```

## Test files

| File                                 | Covers                                                                                                                    |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------- |
| `tests/test_adb_controller.py`       | `adb devices` parsing, `wm size`, tap/swipe construction, `FakeRunner`                                                    |
| `tests/test_config_and_layout.py`    | config defaults, ROI scaling to other resolutions, profile validation                                                     |
| `tests/test_vision_and_detection.py` | template matching, dedupe, progress measurement, station states, synthetic frames                                         |
| `tests/test_real_frames.py`          | **real screenshots**: menu icon vs order card, meter monotonicity, red card border not read as meter, lobby has no orders |
| `tests/test_entry_gate_real.py`      | Mulai button detection/tap on the real lobby frame                                                                        |
| `tests/test_ticket_guard.py`         | bounded/passive sessions, watchdog, abandoned body, kill refused by policy, lobby wait                                    |
| `tests/test_record_pipeline.py`      | recorder→ffmpeg→ffprobe round trip; `poll_until` contract                                                                 |

## Synthetic vs real

`tests/synthetic.py` builds a deterministic 720x1280 frame (stations, progress
bars, products). It exists to test geometry logic (bar position, tile bands,
product above tile) without a device.

`assets/fixtures/real/` holds untouched device frames:

```
003.png 004.png 005.png 006.png   # consecutive gameplay frames (3 s apart)
lobby_01.png                      # lobby with the Mulai button
button_mulai.png                  # harvested button template
```

Regression rule: **every verified device finding becomes a test in
`test_real_frames.py`.** That is how the deadline meter (0.953 → 0.722 → 0.491 →
0.254) is protected against silent breakage.

## Fakes

- `FakeRunner` — substitutes the `adb` binary for `AdbController` tests.
- `FakeAdb` (in `test_ticket_guard.py`) — serves a real lobby PNG, records
  taps/kills, can simulate a dead post-kill screen or a device that never
  returns to the lobby.

Fakes never let a test claim device behaviour; they only test _our_ logic
against a known screen.

## Skipped test

`test_record_video_dry_run_produces_a_playable_clip` skips when no device is
attached. It is an end-to-end check of recorder → MP4 → ffprobe, so it must not
silently pass without hardware.

## Adding a test for a new finding

1. Save the frame into `assets/fixtures/real/` with a descriptive name.
2. Assert the property (confidence range, box, monotonicity), not the exact
   pixel value.
3. If the property depends on a threshold, cite the measurement in a comment.

## Known test-time gotchas

- `TicketGuard.poll_until` subtracts `margin` (0.3 s) before its first check —
  short windows legitimately run zero iterations. Use a larger window plus a
  small `margin` when testing invocation.
- Timing assertions on a loaded i5-6200U need slack; assert upper bounds, not
  equality.
- Never assert wall-clock equality between a fake's clock and the guard's.
