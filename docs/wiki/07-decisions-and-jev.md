# Decisions & Jev

## Loop

`core/state_machine.py`:

```
observe (screenshot + detect)
  → update temporal state (customers, stations, ready items)
  → decide (deterministic scheduler; Jev only for ambiguous states)
  → execute (guarded, verified action)
  → verify (screen changed? state changed?)
  → recover if unknown (bounded retries) or stop
```

Every iteration is logged with the observation, the chosen action, its
confidence, and the verification result.

## Deterministic scheduler is the primary brain

`core/cooking_scheduler.py` ranks candidate actions by priority:

| Rank | Rule                                          | Rationale                     |
| ---- | --------------------------------------------- | ----------------------------- |
| 1    | prevent burning / failing food                | worst outcome: lost product   |
| 2    | serve a ready dish before the customer leaves |                               |
| 3    | customers near their deadline                 | uses measured `deadline_fill` |
| 4    | use an idle station                           | throughput                    |
| 5    | anticipate the next order (only if safe)      |                               |
| 6    | avoid repeated actions / double serves        | dedupe windows                |

### Urgency source

```python
fill = customer.deadline_fill
urgency = fill * 1000                  # smaller = more urgent
```

Customers whose meter could not be read get `1e9` so they never preempt a
measured customer; no fake deadline is invented. (An older version used "how
long we have seen them", which was retracted once the meter was measured.)

### Safety gates inside the scheduler

- no action on a customer whose order confidence < `order_confidence_threshold`
- no action on a station in `unknown` state
- `serve_dedupe_window_seconds` (4.0) prevents double-serve
- `dedupe_window_seconds` (0.6) prevents double-tap
- `stale_customer_seconds` (6.0) drops customers that vanished
- `min_deadline_margin_seconds` (1.2) skips work that cannot finish in time

## Action executor

`core/action_executor.py`:

- resolves an action to a point (station tap, customer tap, assembly anchor),
- refuses points inside `forbidden` zones,
- refuses transaction UI (purchase / top-up / confirmation),
- honours `dry_run` (default **true** in `config.yaml`),
- verifies success by frame diff (`frame_diff_threshold: 2.0` mean abs diff) and
  retries within `detection_timeout_seconds`,
- keeps `_last` tap + timestamp for dedupe,
- never taps arbitrary coordinates chosen by a model.

## Jev adapter (`core/jev_client.py`)

Optional. Off by default (`jev.enabled: false`, no API key present).

| Provider        | Model            | Endpoint                                               |
| --------------- | ---------------- | ------------------------------------------------------ |
| A — OpenCode    | `jev-1.13-free`  | `https://opencode.ai/inference/systemone/v1/systemone` |
| B — Codiv       | `openjev-latest` | `https://api.codiv.ai/v1/systemone`                    |
| visual analysis | `clef-flash-1.0` | Codiv                                                  |

### Contract

```json
{
  "remaining_seconds": 25,
  "customers": [
    { "id": "customer_1", "order": "burger", "deadline_seconds": 8 }
  ],
  "stations": { "grill": "ready", "fryer": "busy" },
  "ready_items": ["burger_patty"]
}
```

The model may only return one of the enumerated actions:

`COLLECT_READY_ITEM`, `START_COOKING`, `ASSEMBLE_ORDER`, `SERVE_CUSTOMER`,
`WAIT`, `REOBSERVE`

### Guardrails

- output is validated against the current observation before execution; anything
  else is discarded;
- no coordinates, no free-form movement, ever;
- rate limited (`max_requests_per_minute: 6`,
  `min_seconds_between_requests: 4.0`), cached (`cache_ttl_seconds: 6.0`),
  event-driven — never per frame;
- on error / timeout / unavailable → automatic fallback to the deterministic
  scheduler, the run continues.

Jev is an advisor for genuinely ambiguous states, not a controller.

## Recovery

- unknown state → re-observe up to `unknown_state_recovery_attempts` (2)
- screenshot on every error, saved under `logs/`
- `max_actions_before_resync` (40) forces a fresh observation
- emergency stop available from `main.py run` (Ctrl-C) and from the state
  machine itself when the screen no longer matches any known state

## Metrics

The state machine reports a per-run summary: orders detected, actions executed,
verified successes, dedupe hits, recovery count, and entry status. Saved next to
the run log so success rate is measurable rather than claimed.
