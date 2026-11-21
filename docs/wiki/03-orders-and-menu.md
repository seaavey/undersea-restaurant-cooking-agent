# Orders & menu

## Where orders live

Orders are **tall cream cards to the right of each customer**, not small bubbles
above them. Each card carries:

- a dish illustration (identified against `order:*` templates),
- a blue ticket icon with a **number** (55 / 50 / 11 / 22 …),
- optionally a red header like **"Tergesa 10%"** (urgent),
- a **vertical meter on its left edge** (drains over time, see below).

Measured card geometry (frame 006, 1612x720):

| Card  | Region                  | Icon hit                            | Number            |
| ----- | ----------------------- | ----------------------------------- | ----------------- |
| left  | x 900..1010, y 75..330  | pizza @ (931,168,58,40) conf 0.858  | 55, "Tergesa 10%" |
| right | x 1150..1250, y 90..330 | pizza @ (1175,168,58,40) conf 0.865 | 50                |

Profile ROI `orders` in `assets/profiles/itel_p661n_1612x720.yaml` covers
`x 890..1260, y 60..340`, which contains both cards plus room for a third.

## Dish identities (six)

| Canonical key | In-game label  | Notes                     |
| ------------- | -------------- | ------------------------- |
| `burger`      | Burger         |                           |
| `soda`        | Soda           | drink dispenser           |
| `pizza`       | **Piza**       | game spells it with one z |
| `icecream`    | Es Krim        | soft-serve machine        |
| `fries`       | Kentang Goreng | fryer                     |
| `chicken`     | Ayam Goreng    | fryer                     |

Templates:
`assets/templates/order_{burger,soda,pizza,icecream,fries,fries_row2,chicken_row2}.*`
Harvested by `tools/harvest_menu.py` from `assets/reference/menu_row_1.png` and
`menu_row_2.png`. Background was made transparent and colours quantised to 8
bins per axis so the icon still matches on a different background inside the
game.

Proof that menu art == gameplay art: `order:pizza` matches the icon inside real
order cards at **0.858 / 0.865**.

## Alias resolution

`core/order_detector.py::canonical_item` maps any template suffix or label to
the canonical key via sidecar `aliases` then `BUILTIN_ALIASES`:

```
burger → burger
soda / drink / cola / minuman → soda
pizza / piza → pizza
icecream / ice_cream / es_krim / dessert → icecream
fries / kentang / kentang_goreng / french_fries → fries
chicken / ayam / ayam_goreng / fried_chicken → chicken
```

Add new spellings there rather than renaming templates.

## Bubble/card → customer matching

Do **not** match by proximity alone; two customers can share one card.

```
for each card (sorted left→right):
    candidates = icons with dy = card_cy - icon_cy
                 where 0 <= dy <= 4 * card_height
    pick nearest, then mark that icon as consumed
```

Consuming icons is what prevents two customers from reporting the same order.

## Deadline meter — measured behaviour

| Property                    | Value                                     |
| --------------------------- | ----------------------------------------- |
| track                       | y 110..278, width 11 px                   |
| left card x                 | 921..931                                  |
| right card x                | 1162..1172                                |
| fill                        | green, BGR (30, 208, 79)                  |
| drain (4 frames, 3 s apart) | 0.953 → 0.722 → 0.491 → 0.254             |
| reader                      | `core/card_meter.py::read_vertical_meter` |

Wired into `OrderSlot.deadline_fill` / `deadline_confidence`; the scheduler
turns it into urgency (`fill * 1000`, smaller = more urgent) instead of
inventing a deadline for customers whose meter could not be read.

`UNVERIFIED`: that the fill fraction is proportional to remaining seconds. Only
monotonic drain has been observed.

## The numbers on cards are points, not timers

Frame 0024 (passive recording) shows cards reading **11** (Es Krim) and **22**
(Ayam Goreng) while the session bar shows **22**. They are unrelated: card
numbers are reward points, the bar is session progress.

## Live detections recorded so far

| Session       | Detected orders                                                  |
| ------------- | ---------------------------------------------------------------- |
| bounded run 1 | soda, soda, soda                                                 |
| bounded run 2 | icecream, soda, burger                                           |
| bounded run 3 | burger, fries, fries_row2, pizza                                 |
| passive clip  | icecream → +chicken → chicken,chicken,icecream → burger → pizza… |

## Observed blocker

Frame from the passive recording shows:

> **"Bahan tidak tersedia: Bawang Bombai"** — ingredient unavailable (onion)

So availability must be part of the plan, not just timing. No ingredient-shelf
ROI is calibrated yet.

## Observation shape

```json
{
  "customers": [
    {
      "id": "customer_1",
      "order": "icecream",
      "quantity": 1,
      "confidence": 0.938,
      "customer_confidence": 0.938,
      "box": { "x": 700, "y": 162, "w": 33, "h": 54 },
      "tap": [716, 189],
      "served": false,
      "deadline_fill": null
    }
  ],
  "stations": [],
  "ready_items": ["1", "order:burger"],
  "timer_ratio": 0.904,
  "warnings": ["no customer:* template; using order bubble as customer anchor"]
}
```

`warnings` is not noise: it tells you a fallback was used and confidence is
lower than it looks.
