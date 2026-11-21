# Ticket guard

## Why this module exists

Starting a session consumes a ticket. The user has **1** ticket and explicitly
forbids force-closing the game. Every session therefore has to be:

- bounded (short window),
- observable (frames saved for later analysis),
- and **non-destructive** to the running game.

`core/ticket_guard.py` owns that contract.

## Two modes

| Mode                  | Method                                     | Game at the end             | When                                              |
| --------------------- | ------------------------------------------ | --------------------------- | ------------------------------------------------- |
| **passive** (default) | `start_passive()`                          | **left running**, untouched | recording, observation, calibration               |
| bounded + kill        | `start_bounded()` with `kill_enabled=True` | force-stopped               | legacy ticket saver, must be requested explicitly |

### Force-stop is refused by default

```python
guard = TicketGuard(adb=controller)      # kill_enabled defaults to False
guard.force_stop()                       # → False, logs
                                         #   "force-stop refused (kill disabled by policy)"
guard.force_stop(force=True)             # explicit override only
```

The recorder exposes it as `--bounds passive` (default) vs `--bounds kill`.

**History:** a force-stop fired from a `finally` block on a recording that had
already produced 0 usable frames — the ticket was spent for nothing. That is why
the default was inverted.

## Ticket reading

`read_ticket()` reads the digit beside the ticket icon on the lobby "Mulai"
button (box `1257,602,276,92`, number zone = right 40 % of it).

Method (measured, not guessed):

1. HSV mask of **dark orange-brown** glyph pixels: `V<150 & S≥140`, plus
   `V<200 & H<30 & S≥120`. The button face is V>200; the icon's white highlight
   is S<80.
2. Connected components; keep digit-sized blobs (w 3–30, h 8–40).
3. Take the rightmost; pad by 4 px.
4. Identify against `assets/templates/digits/*` using a binary mask resized to
   32x48 and compared by pixel agreement.

Observed: `count=1`, confidence **0.862–0.944**.

Returns `TicketReading(None, 0.0)` — never raises — when the button area is not
on screen (portrait frame, launcher, transition). One crash here previously
aborted an entire recording.

## Deadline enforcement (three layers)

1. **Cooperative** — the body receives `deadline` and `poll_until()` refuses to
   start an iteration that would not fit, including a guard against a body whose
   first call would already overflow.
2. **Watchdog thread** — at the deadline, if the body is still running, the
   package is stopped (only when `kill_enabled`).
3. **Worker thread** — `start_bounded`/`start_passive` never block on a hung
   body; they return at the deadline and report
   `"body still running at deadline; abandoned"`.

### `poll_until` semantics

```python
guard.poll_until(deadline, body, poll=1.0, margin=0.3)
```

- `body` **must accept `deadline=`** — it is called as a keyword.
- `margin` is subtracted before the first check, so a window shorter than the
  margin runs **zero** iterations (this is intentional: never start work you
  cannot finish).

## Waiting for the lobby

After a session the game goes through loading screens. Reading the ticket right
away fails (the button region is not there). `wait_for_lobby(timeout, poll)`
polls until the Mulai button is visible again and returns `None` on timeout — it
never invents a reading.

## Result object

```python
BoundedSession(
    started, killed, session_seconds, body_seconds,
    ticket_before, ticket_after, detail,
    body_result, body_error, events,
)
```

`events` is the audit trail: tap position, watchdog firing, force-stop, ticket
read failures, abandoned body. Read it before believing `detail`.

## Numbers from real runs

| Run               | ticket        | body   | outcome                       |
| ----------------- | ------------- | ------ | ----------------------------- |
| bounded 23 s #1   | 1 → 1         | 17.0 s | 3 orders detected             |
| bounded 23 s #2   | 1 → 1         | 17.0 s | 3 customers                   |
| passive recording | 1 → (unknown) | 73.8 s | 101 frames, game left running |

`ticket_after` shows `unknown` when the lobby could not be reached (device
unplugged, game on a different screen). That is reported, not hidden.

## Rules for anyone extending this

1. Never add a kill path without an explicit flag.
2. Never read the ticket _inside_ the budget window — it costs ~1 s.
3. Never let a body extend its own deadline.
4. Always record `events` to disk next to the session JSON.
