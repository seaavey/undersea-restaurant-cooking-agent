# Recording & analysis

## Pipeline

```
phone screen ──adb exec-out screencap -p──▶ PNG frames ──▶ ffmpeg (libx264) ──▶ MP4
                                                    │
                                                    └──▶ sidecar .frames.json (timestamps)

MP4 ──ffmpeg decode──▶ BGR frames ──▶ OrderDetector ──▶ frames.jsonl + timeline.json
```

## 1. Record

```bash
# passive: taps nothing, never force-closes the game (default)
python tools/record_video.py --seconds 60 --fps 6 --no-tap --out logs/capture/x.mp4

# bounded session with the Mulai tap
python tools/record_video.py --seconds 23 --fps 6 --out logs/capture/x.mp4
```

Options:

| Flag               | Meaning                                                          |
| ------------------ | ---------------------------------------------------------------- |
| `--seconds`        | hard wall-clock window                                           |
| `--fps`            | **nominal** output frame rate (playback speed), not capture rate |
| `--no-tap`         | do not tap Mulai at all                                          |
| `--bounds passive` | stop recording at the deadline, leave the game running (default) |
| `--bounds kill`    | legacy: force-stop at the deadline (requires permission)         |

### Why frames are slow

Each `screencap` costs 0.4–1.3 s on this device → **~1.3 fps** real capture. The
MP4 is written at `--fps` so it plays at a watchable speed, and the real
timestamps are in the sidecar:

```json
{ "t": 3.42, "size": [1612, 720], "capture_seconds": 1.07 }
```

Never treat MP4 time as game time. Use `t` from the sidecar, or the frame index.

### Crash safety

ffmpeg runs with `-movflags +faststart -flush_packets 1`, so the MP4 stays
readable even if the recorder is killed. Without this, a killed recorder leaves
a file with no moov atom and `ffprobe` refuses it entirely (4.7 MB were lost
this way once).

## 2. Extract frames

```bash
python tools/extract_frames.py logs/capture/x.mp4 --fps 2  --out logs/frames/x
python tools/extract_frames.py logs/capture/x.mp4 --every 3 --out logs/frames/x3
python tools/extract_frames.py --dry-run          # check ffmpeg/ffprobe presence
```

- `--fps N` → N frames per second (recommended).
- `--every N` → every Nth source frame. **Broken on ffmpeg n9**: the `-vsync`
  option was removed. Use `--fps` until the flag is rewritten.

Output is PNG (`0001.png`, …) plus `meta.json` with the probe result.

## 3. Track behaviour

```bash
python tools/track_behavior.py logs/capture/x.mp4 --every 3 --out logs/analysis/x
python tools/track_behavior.py logs/capture/x.mp4 --every 3 --annotate   # + PNGs
```

Outputs:

**`frames.jsonl`** — one line per analysed frame:

```json
{
  "frame": 66,
  "active": false,
  "diff": 5.97,
  "sig_delta": 0.4,
  "orders": ["icecream"],
  "customers": [{ "id": "customer_1", "item": "icecream", "tap": [716, 189] }],
  "stations": [],
  "timer_ratio": 0.904
}
```

- `diff` = mean absolute difference of the grey frame vs the previous one (an
  activity score; `--active-threshold` default 6.0).
- `sig_delta` = difference of an 8x8 luminance signature (cheap screen-change
  probe).

**`timeline.json`** — coarse structure:

```json
{
  "frames_analysed": 34,
  "active_frames": 21,
  "idle_frames": 13,
  "segments": [{"kind": "active", "start": 15, "end": 60, "frames": 16}, ...],
  "order_set_changes": [
    {"frame": 66, "from": [], "to": ["icecream"]},
    {"frame": 81, "from": ["chicken_row2","chicken_row2","icecream"], "to": ["chicken_row2"]}
  ],
  "timer_ratios": [0.901, 0.904, 0.918, 0.921]
}
```

`order_set_changes` is the useful signal: it marks the frames where the visible
order set changed — a strong hint that the user served a dish or a customer
left.

## Performance notes

| Config                               | Cost                    |
| ------------------------------------ | ----------------------- |
| `--every 3` over 101 frames          | ~30 s                   |
| `--every 1` (101 frames) + detection | > 400 s on the i5-6200U |

Detection dominates. For long clips, either subsample (`--every`) or restrict
detection to the order ROI.

## Real run (the one that worked)

```
captured 101 frames in 73.8s (real 1.3 fps) -> logs/capture/behavior_long.mp4
ffprobe: 1612x720, 6/1 fps, nb_frames=101, duration=16.83 s
extracted 34 frames (fps 2)
tracked: 21 active / 13 idle, 9 order-set changes
```

## Legacy session recorder

`tools/record_session.py` + `tools/replay_session.py` (and `main.py record` /
`main.py replay`) store per-frame PNGs plus `frames.jsonl` / `events.jsonl` /
`meta.json` for offline replay through `ReplayCapture` in `core/recorder.py`.
Use that when you need pixel-exact replay; use `record_video.py` when you need a
watchable clip.
