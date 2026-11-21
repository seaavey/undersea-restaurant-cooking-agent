# Vision & templates

## Pipeline

```
screencap PNG → decode (BGR) → region of interest (profile) → template match
    → threshold → temporal tracking → Detection(name, box, confidence)
```

Nothing runs on the full frame if a ROI exists. ROIs come from the profile, so
the same code works at any resolution.

## Template policy

A template participates in detection **only** if its sidecar JSON gives it a
semantic `name`:

| Prefix               | Meaning                         | Example         |
| -------------------- | ------------------------------- | --------------- |
| `order:`             | dish identity (order card icon) | `order:pizza`   |
| `station:`           | cooking station                 | `station:grill` |
| `product:`           | finished product on a station   | `product:patty` |
| `customer`           | exact name, customer marker     | `customer`      |
| `button:` / `entry:` | lobby entry button              | `button:mulai`  |

File names are irrelevant. `order_burger.png` with no sidecar is ignored.

### Sidecar example

```json
{
  "name": "order:pizza",
  "threshold": 0.82,
  "multiscale": [0.9, 1.0, 1.1],
  "use_grayscale": true,
  "aliases": ["piza"],
  "source": "menu screenshot, assets/reference/menu_row_1.png",
  "box": { "x": 336, "y": 42, "w": 78, "h": 54 }
}
```

The `source` and `box` fields make a template auditable: where it came from and
how big it was when cut.

## Matching settings (config.yaml → `vision`)

| Key                           | Value             | Note                        |
| ----------------------------- | ----------------- | --------------------------- |
| `confidence_threshold`        | 0.78              | general detections          |
| `order_confidence_threshold`  | 0.82              | stricter for dish identity  |
| `match_method`                | `ccoeff_normed`   |                             |
| `multiscale`                  | `[0.9, 1.0, 1.1]` | handles minor scale drift   |
| `max_detections_per_template` | 6                 |                             |
| `use_grayscale`               | true              | faster, adequate for UI art |
| `temporal_window`             | 3                 | frames considered           |
| `temporal_min_hits`           | 2                 | must appear twice           |

## Deduplication (important)

Multiscale matching produces near-duplicates: at 0.9x and 1.0x the same icon
overlaps with IoU ≈ 0.8, which is **not** distinguishable from two real
neighbours. Dedupe by **centre distance** instead:

```python
if distance(a.center, b.center) <= 0.45 * min(a.w, a.h, b.w, b.h):
    keep_the_higher_confidence()
```

`IoU`-based dedupe was tried first and merged distinct customers.

## Progress measurement (`measure_progress_station`)

Order of preference:

1. `progress:<station>` anchor → explicit bar box.
2. Bottom 22 % band of the station tile, extended left/right by 2× width.
3. Whole tile (last resort, lowest confidence).

For low-contrast bars, brightness against the surround is used and the method is
reported as `filled` / `empty` instead of a ratio; confidence is lower and the
state machine requires a trend confirmation before acting.

## Deadline meters (`core/card_meter.py`)

`read_vertical_meter(img, box, fill_bgr=..., tolerance=..., min_saturation=...)`
returns `MeterReading(fill, confidence, method, box)`.

Anchor methods:

| Method            | Meaning                                                |
| ----------------- | ------------------------------------------------------ |
| `vertical-bottom` | fill grows from the bottom edge (used for order cards) |
| `vertical-top`    | fill grows from the top edge                           |
| `vertical-mid`    | no clear anchor, confidence reduced                    |

Order-card frames are red/orange and match green-hue tests, so always pass an
explicit `fill_bgr` **and** a tight box.

## Digit reading (OCR-free)

`core/countdown.py::digit_countdown` matches 1–2 digits inside a ROI against
`assets/templates/digits/*` (sidecar `name` is the digit itself).

Digit templates are tiny (≈9x13 px). Plain `matchTemplate` on them scores ≈0.41
even for the identical digit, because the background under them varies. The
working method is a **binary HSV mask resized to a 32x48 grid**, compared by
pixel agreement (`_digit_masks` / `_identify_digit` in `core/ticket_guard.py`).

Currently only `1` exists, harvested from the lobby ticket counter.

## Confidence contract

- Every detection carries a confidence.
- Below `order_confidence_threshold`, the order is treated as `unknown` and the
  state machine refuses to act on it.
- A station read as `unknown` is never tapped.
- `almost_ready` requires progress ≥ 0.8 **and** |slope| ≤ 0.06 over ≥ 2
  samples.

## Debugging images

```bash
python tools/zoom_crop.py frame.png out.png X Y W H ZOOM   # inspect a region
python tools/probe_meter.py --help                        # meter measurement
python tools/probe_meter_geometry.py                      # meter geometry sweep
```
