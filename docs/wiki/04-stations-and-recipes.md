# Stations & recipes

## Station landscape (from real frames)

Observed machine positions in 1612x720 (frame 006 analysis, approximate):

| Station                | Area                     | Notes                   |
| ---------------------- | ------------------------ | ----------------------- |
| drink dispenser (soda) | x 192..389, y 158..425   | red machine, far left   |
| soft-serve (ice cream) | x 112..338, y 365..720   | pink machine            |
| fryer (2 baskets)      | x 350..559, y 496..630   | bubbles when cooking    |
| oven (3 doors)         | x 600..882, y 500..720   | centre                  |
| bun basket             | x 970..1181, y 503..632  |                         |
| grill (4 slots)        | x 1163..1427, y 342..550 | patties in a tray below |
| sink                   | x 1474..1612, y 477..720 | far right               |

Counter ingredients seen: empty plates, cutting board (purple onion, pepperoni),
round buns, tomato + lettuce, chicken/potato tray, raw patties.

Reference crops live in `assets/reference/stations/` (`fryer.png`, `oven.png`,
`grill.png`, `prep_board.png`, `tray_meat_nugget.png`).

> These regions are **observations**, not yet `station:*` templates. Detection
> currently reports **0 stations** on live frames because no template or ROI is
> calibrated. That is the next blocking task.

## Station state model

`_station_state` in `core/order_detector.py` returns one of:

| State     | Meaning                                            |
| --------- | -------------------------------------------------- |
| `idle`    | no product, nothing cooking                        |
| `busy`    | cooking in progress                                |
| `ready`   | product finished and waiting                       |
| `burnt`   | product destroyed (needs `product:burnt` template) |
| `unknown` | not enough confidence → **never tapped**           |

Progress comes from `measure_progress_station`; when the bar is low contrast the
method degrades to `filled`/`empty` with the state confirmed by trend.

## The countdown question (open)

Earlier assumption: _a machine shows a ~3 s countdown before the product is
ready, tap at that moment._ **Not supported by evidence.**

What the passive recording shows:

- fryer baskets bubbling: **no number, clock, or bar attached**
- grill, oven, soft-serve, drink dispenser: same
- the only clock on screen is the session bar top-centre

`core/countdown.py` still implements the capability in case a timer ROI is
found:

```python
digit_countdown(engine, frame, roi, digits)  → CountdownReading(seconds, confidence)
ProgressDrain(window=4).update(station_id, progress, state) → {progress, slope, almost_ready}
```

`almost_ready` = state `busy` AND progress ≥ 0.8 AND |slope| ≤ 0.06.

To enable it, add to the profile:

```yaml
anchors:
  timer:fryer: { x: ..., y: ..., w: ..., h: ... }
```

and harvest digit templates 0–9 into `assets/templates/digits/`.

## Recipe schema

```yaml
name: burger
validated: false # ← gate: the scheduler refuses anything not true
serves: 1
duration_hint: 0.0
notes: "where this came from"
steps:
  - op: move
    target: shelf
  - op: select
    ingredient: bun
  - op: assign_station
    station: grill
  - op: wait
    seconds: 0.0 # must be measured, never guessed
  - op: collect
    station: grill
  - op: assemble
    item: burger
  - op: serve
    customer: any
```

### Operations

| `op`             | Effect                                         |
| ---------------- | ---------------------------------------------- |
| `move`           | slide / scroll a carousel (`target` names it)  |
| `select`         | choose an ingredient by name                   |
| `assign_station` | put the current item on a station              |
| `wait`           | idle for `seconds` (must be measured)          |
| `collect`        | take the product from a station                |
| `assemble`       | combine into a dish                            |
| `serve`          | deliver to a customer (`any` or a customer id) |

### The validation gate

`core/recipe_engine.py` only exposes a recipe to the scheduler when
`validated: true`. Validation must come from replaying a recorded session, not
from optimism. `main.py doctor` reports:

```
no *validated* recipes: scheduler will refuse to cook
```

That warning is the correct state of the project right now.

`assets/recipes/example_burger.yaml` is explicitly a **documentation example**,
not a real recipe.

## What must be learned from a recording

1. Which station makes which dish (fryer → fries/chicken? grill → patty?).
2. Ingredient order and whether assembly is required.
3. Real `wait` durations — measured, not estimated.
4. What "ready" looks like visually (product sprite on the station? glow?).
5. How ingredient shortage ("Bahan tidak tersedia") is signalled and handled.

Until these are recorded, adding recipes is guessing — which the project
forbids.
