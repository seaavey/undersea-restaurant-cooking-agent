# Real-device validation checklist (next authorized session)

Companion to `real-device-validation.md`, which records the **measured**
2026-11-23 capture session. This file is the _procedure_ for the next session,
including the checks that did not exist then (journal preflight, semantic
advisor admission, held-out scale validation).

**Status: NOT EXECUTED.** `adb devices` returned an empty list when this was
written, so every item below is unrun. Do not quote any number from this file.

Device: reference Android device, `10608373C6104128`, landscape 1612x720 at runtime. The
scrcpy stream is 1600x720 because MediaCodec aligns the width to 16 — read the
geometry from ffmpeg's stderr, never from `wm size`.

## 0. Preconditions — all free

```bash
cd ~/Projects/undersea-restaurant-cooking-agent
adb devices -l                          # must name the device, not just "attached"
.venv/bin/python main.py doctor         # capture.problems == [], usable == true
.venv/bin/python -m pytest -q           # expect 746 passed, 29 skipped, 0 warnings
                                        # (746 is this tree; re-read the number, do not assume)
.venv/bin/python main.py journal --list # must exit 0 with no BLOCKING line
```

`journal --list` is new and it matters: if an earlier run left an irreversible
gesture unresolved, a live start now refuses (exit 3) instead of buying another
round. Look at the game screen before reconciling — the CLI will not accept a
verdict without `--observed`:

```bash
.venv/bin/python main.py journal --reconcile <action_id> \
    --observed no_round --reason "lobby visible, no round running"
```

If ADB dropped after a scrcpy restart (a known failure on this device):

```bash
adb reconnect
```

## 1. Read-only diagnostics — no ticket

```bash
adb -s 10608373C6104128 shell getprop ro.product.model
adb -s 10608373C6104128 shell wm size          # portrait; NOT the stream geometry
adb -s 10608373C6104128 shell dumpsys battery
.venv/bin/python main.py jev-check
```

Record model, `wm size`, battery/temperature, and whether `codiv` is reachable.

## 2. Passive scrcpy capture benchmark — no ticket, read-only

```bash
.venv/bin/python tools/benchmark_capture.py --provider scrcpy --duration 60 \
    --warmup 3 --json-out logs/bench/next-scrcpy-$(date +%Y%m%d-%H%M%S).json
```

In a second shell, sample the host while it runs:

```bash
pidstat -p $(pgrep -f "scrcpy|ffmpeg" | tr '\n' ',' | sed 's/,$//') 1 60 \
    > logs/bench/pidstat-scrcpy-$(date +%Y%m%d-%H%M%S).txt
```

Record: frames published, `capture_to_decision` p50/p95/p99, decode ms, vision
ms, CPU% of one core, peak RSS, dropped frames. Compare against the 2026-11-23
figures (c2d p50 162.6 ms, p95 243.9 ms, CPU 172.9 %) — they are the sanity
anchor, not a target to beat.

## 3. Passive ADB raw benchmark — no ticket

```bash
.venv/bin/python tools/benchmark_capture.py --provider adb_raw --duration 60 \
    --warmup 3 --json-out logs/bench/next-adb-$(date +%Y%m%d-%H%M%S).json
```

Alternate `A S S A A S S A A S` with step 2 to spread thermal bias, as the
earlier session did. `capture` is **not** comparable across providers (ADB
includes the whole device cost; scrcpy's device work is on the decoder thread) —
compare `capture_to_decision` only.

## 4. CPU and RSS under perception load — no ticket

Replay a real recording at full rate while sampling resources:

```bash
.venv/bin/python tools/replay_session.py <recording>/frames.jsonl --actions &
REPLAY_PID=$!
pidstat -p $REPLAY_PID 1 120 > logs/bench/pidstat-replay-$(date +%Y%m%d-%H%M%S).txt
wait $REPLAY_PID
```

Record: `detect()` p50/p95, tick p50/p95, peak RSS, CPU%. The offline soak
measured **+0.3 MiB over 200 rounds** (17.2 → 17.6 MiB); a device run should
show the same plateau. Growth beyond that is a real finding, not noise.

## 5. Full perception benchmark — no ticket

```bash
.venv/bin/python tools/benchmark_capture.py --frames assets/fixtures/real --iterations 3
```

Then per-stage numbers from a replay: capture, decode, detect, order-strip,
kitchen, scheduler, capture-to-decision. Compare the _shape_ against
`PROGRESS_PERF.md` (`detect()` p50 46.35 ms offline); a device is slower, so
equality is not the gate.

## 6. Advisor responsiveness — network only, no ticket

During a dry run (zero taps), watch the counters:

```bash
.venv/bin/python main.py play --dry-run --round-seconds 60 2>&1 | rg "advisor|jev"
```

Record: submitted, received, `adopted`, **`agreed_with_scheduler`**, rejected
stale, rejected unoffered, rejected in-flight, cache hits/evictions, and tick
p95.

The gate is: **tick p95 must not inflate while a request is in flight.**
Adoption is not the metric to pass — after the semantic-admission fix, `adopted`
includes answers that merely agreed with the scheduler. Usefulness is
`adopted - agreed_with_scheduler`, and it cannot be judged useful without
knowing whether the different pick was _better_, which needs the annotated
rounds below.

## 7. Long-running resource stability — no ticket

```bash
for i in 1 2 3; do
  .venv/bin/python tools/replay_session.py <recording>/frames.jsonl --actions
done
```

Sample `VmRSS` from `/proc/<pid>/status` every 30 s. Pass conditions: RSS flat
after warm-up; `/proc/<pid>/fd | wc -l` stable; `Threads:` in
`/proc/<pid>/status` stable; no orphaned `scrcpy` or `ffmpeg` children
(`pgrep -a scrcpy` empty after exit).

## 8. One authorised gameplay round — REQUIRES EXPLICIT AUTHORISATION

This spends a ticket. Do not run it because it appears in this file. Two
separate confirmations are needed in the session: permission to spend, and the
cap.

Read the cost from the round-start UI, **not** the top-right HUD balance:

```bash
.venv/bin/python -c "from core.ticket_guard import read_round_cost; print(read_round_cost())"
```

```bash
.venv/bin/python main.py play --live --yes --round-seconds 180
```

During the round, watch: capture FPS, tick p50/p95, actions dispatched,
`serve_verify` by source (`after_frame` vs `recapture`), advisor counters, and
that `force-stop` is never attempted (it must not be — `kill_enabled=False` logs
a refusal by policy).

## 9. Serve ground-truth collection — no ticket, needs human eyes

```bash
.venv/bin/python tools/pair_serve_evidence.py \
    --events logs/rounds/play_round_events-<run_id>.jsonl \
    --frames <recording>/frames.jsonl \
    --round <round-name> \
    --out logs/labels/workitems.jsonl
```

(`--sessions` is not a flag; the three inputs it actually needs are the round
events, a frame source, and an output path. Use `--screenshots <dir>` instead of
`--frames` when the evidence is a flat directory of PNGs.)

A human fills `label` + `evidence_frames` for the items they can judge, leaving
the rest `unscored`. The validator enforces:

- annotator `agent` is rejected — the agent's own verdict is not evidence;
- `success` and `expired` require ≥2 distinct evidence frames;
- `ambiguous` and `unscored` require none, because they assert nothing.

```bash
.venv/bin/python tools/evaluate_serve_labels.py logs/labels/workitems.jsonl
```

Report precision and recall **separately**, never as one accuracy figure. Below
20 comparisons the report prints a do-not-quote warning. Remember that the
verifier has no `probable_failure` bucket, so low recall can be caution rather
than error.

## 10. Post-round reconciliation

```bash
.venv/bin/python main.py journal --list       # every irreversible action closed
```

Counter reconciliation has no standalone tool; it is reached through the session
summary, which compares the game's own number against the agent's count:

```bash
.venv/bin/python main.py run --dry-run --duration 1 2>&1 | rg -A12 "counters"
```

`CounterReconciler.reconcile(game_items_served=...)` is also callable directly,
but the game-reported value has to come from the post-round screen — the agent
must not substitute its own count for it.

Record: tickets spent (from the UI), rounds completed, game-reported items
served, agent-counted items, and the delta with its explanation.

## Acceptance gate

| item                            | pass condition                                                           |
| ------------------------------- | ------------------------------------------------------------------------ |
| suite                           | green on the device host, 0 warnings                                     |
| journal preflight               | exits 0 before the round and after it                                    |
| capture FPS / c2d p95           | measured and recorded; not worse than the 2026-11-23 anchor by >20 %     |
| tick p95 with advisor in flight | no inflation attributable to the advisor                                 |
| RSS                             | flat after warm-up across three replays (offline: +0.3 MiB / 200 rounds) |
| fds / threads / children        | no growth, no orphans                                                    |
| serve precision                 | measured with ≥20 human labels, or explicitly reported ABSENT            |
| irreversible actions            | all reconciled; no silent loss                                           |
| force-stop                      | never attempted                                                          |
| tickets                         | spend matches the cost read before starting                              |

Anything not measured stays **NOT MEASURED**. A green suite on this host says
nothing about the device.
