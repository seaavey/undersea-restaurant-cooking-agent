# Template assets

Templates are _harvested from your own screenshots_, never hand-drawn. Each
`<name>.png` may have a sidecar `<name>.json`:

```json
{
  "name": "order:burger",
  "source_image": "shot.png",
  "source_box": { "x": 0, "y": 0, "w": 0, "h": 0 },
  "threshold": 0.8,
  "scales": [0.9, 1.0, 1.1],
  "max_instances": 4
}
```

Naming prefixes the detector understands (see `core/order_detector.py`):

| prefix              | meaning                                             |
| ------------------- | --------------------------------------------------- |
| `customer`          | a waiting customer card (any suffix)                |
| `order:<item>`      | the order icon/bubble for `<item>`                  |
| `station:<id>`      | a cooking station, `<id>` matches recipe `station:` |
| `ingredient:<name>` | an ingredient slot on the shelf                     |
| `product:<item>`    | a finished dish icon (on station or plate)          |
| `misc:<name>`       | anything else (timer digits, buttons, etc.)         |

Start with 2–4 customers, every station, and one template per known dish. Run
`python main.py calibrate` twice (once with an empty restaurant, once busy) so
`state` cues differ; the progress reader works per station box.
