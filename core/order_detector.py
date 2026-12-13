"""Customer / order / station detection built on top of VisionEngine.

The detector never decides *what the game means*; it maps templates found in
the calibrated ROIs into `GameObservation` objects with confidences. Order
identity comes from templates named `order:<item>` harvested during
calibration. If no such template exists, the slot is reported as `unknown`
and the state machine will refuse to act on it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .card_meter import read_vertical_meter
from .layout_profile import LayoutProfile
from .types import Box, Detection, Point
from .vision_engine import TemporalTracker, VisionEngine

ORDER_PREFIX = "order:"
STATION_PREFIX = "station:"
INGREDIENT_PREFIX = "ingredient:"
PRODUCT_PREFIX = "product:"
SHORTAGE_PREFIX = "shortage:"


def canonical_item(name: str) -> str:
    """Map a template suffix to the canonical dish key used by recipes.

    `order:pizza`, `order:piza`, and an alias-tagged `order:fries_row2` (whose
    sidecar lists `kentang_goreng`) all resolve to one menu key. The alias
    table lives in each template's sidecar (`aliases`), with a small built-in
    fallback for the Undersea Restaurant menu.
    """
    key = name.strip().lower()
    # Order templates harvested from different menu scroll positions carry a
    # `_row2` suffix (`fries_row2`, `chicken_row2`). That suffix is an artefact
    # of harvesting, never a different dish: a real card draws plain `fries`.
    if key.endswith("_row2"):
        key = key[: -len("_row2")]
    for canon, aliases in BUILTIN_ALIASES.items():
        if key == canon or key in aliases:
            return canon
    return key


BUILTIN_ALIASES = {
    "burger": ("burger",),
    "soda": ("soda", "drink", "cola", "minuman"),
    "pizza": ("pizza", "piza"),
    "icecream": ("icecream", "ice_cream", "es_krim", "dessert"),
    "fries": ("fries", "kentang", "kentang_goreng", "french_fries"),
    "chicken": ("chicken", "ayam", "ayam_goreng", "fried_chicken"),
}


@dataclass
class OrderItem:
    """One requested dish on a card, with the quantity already served.

    `remaining is None` means "not read yet" — it must never be treated as 0.
    """

    food: str
    quantity: int = 1
    remaining: int | None = None

    @property
    def outstanding(self) -> int:
        return self.quantity if self.remaining is None else max(0, self.remaining)

    def as_dict(self) -> dict[str, Any]:
        return {"food": self.food, "quantity": self.quantity, "remaining": self.remaining}


@dataclass
class OrderSlot:
    """A single waiting customer + what they want.

    `items` is the real model (a card can ask for several dishes, or the same
    dish several times). `item`/`quantity` remain the flat view used by the
    scheduler's reason strings and the presentation layer.
    """

    id: str
    order_box: Box
    tap_point: Point
    items: list[OrderItem] = field(default_factory=list)
    confidence: float = 0.0
    order_confidence: float = 0.0
    ingredients: list[str] = field(default_factory=list)
    served: bool = False
    first_seen: float = 0.0
    last_seen: float = 0.0
    # deadline meter on the card's left edge (0..1 = how much time is left)
    deadline_fill: float | None = None
    deadline_confidence: float = 0.0

    @property
    def item(self) -> str | None:
        return self.items[0].food if self.items else None

    @property
    def quantity(self) -> int:
        return sum(i.quantity for i in self.items)

    def outstanding(self, food: str) -> int:
        return sum(i.outstanding for i in self.items if i.food == food)

    @property
    def reliable(self) -> bool:
        return bool(self.items) and self.order_confidence >= 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "order": self.item,
            "quantity": self.quantity,
            "items": [i.as_dict() for i in self.items],
            "confidence": round(self.order_confidence, 3),
            "customer_confidence": round(self.confidence, 3),
            "ingredients": list(self.ingredients),
            "box": self.order_box.as_dict(),
            "tap": self.tap_point.as_tuple(),
            "served": self.served,
            "deadline_fill": None if self.deadline_fill is None else round(self.deadline_fill, 3),
        }


@dataclass
class StationSlot:
    id: str
    open_point: Point
    box: Box
    state: str
    progress: float
    progress_confidence: float
    product: str | None
    confidence: float
    job_eta: float | None = None
    tap_sequence: list[Point] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "state": self.state,
            "progress": round(self.progress, 3),
            "progress_confidence": round(self.progress_confidence, 3),
            "product": self.product,
            "confidence": round(self.confidence, 3),
            "box": self.box.as_dict(),
            "tap": self.open_point.as_tuple(),
        }
        if self.tap_sequence:
            out["tap_sequence"] = [p.as_tuple() for p in self.tap_sequence]
        return out


@dataclass
class GameObservation:
    frame_index: int = 0
    width: int = 0
    height: int = 0
    timestamp: float = 0.0
    customers: list[OrderSlot] = field(default_factory=list)
    stations: list[StationSlot] = field(default_factory=list)
    inventory: list[str] = field(default_factory=list)
    ready_items: list[str] = field(default_factory=list)
    ready_sources: dict[str, list[Point]] = field(default_factory=dict)
    recreate_sequences: dict[str, list[Point]] = field(default_factory=dict)
    shortages: list[str] = field(default_factory=list)
    timer_ratio: float = 0.0
    timer_confidence: float = 0.0
    raw_detections: list[Detection] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "frame": self.frame_index,
            "size": [self.width, self.height],
            "timestamp": round(self.timestamp, 3),
            "customers": [c.as_dict() for c in self.customers],
            "stations": [s.as_dict() for s in self.stations],
            "inventory": self.inventory,
            "ready_items": self.ready_items,
            "ready_sources": {
                k: [p.as_tuple() for p in pts]
                for k, pts in self.ready_sources.items()
            },
            **({"recreate_sequences": {
                k: [p.as_tuple() for p in pts]
                for k, pts in self.recreate_sequences.items()
            }} if self.recreate_sequences else {}),
            "shortages": self.shortages,
            "timer_ratio": round(self.timer_ratio, 3),
            "timer_confidence": round(self.timer_confidence, 3),
            "warnings": self.warnings,
        }


def aggregate_foods(foods: list[str]) -> list[OrderItem]:
    """Collapse a card's detected foods into one item per dish with a count.

    One card can ask for the same dish more than once - a live frame on the reference device
    reference device showed four burger icons on a single card. Emitting four `OrderItem`s
    made every consumer serve one and consider the rest unrequested, so the
    duplicate count is carried in `quantity` instead.
    """
    counted: dict[str, int] = {}
    for food in foods:
        key = canonical_item(food)
        counted[key] = counted.get(key, 0) + 1
    return [OrderItem(food=k, quantity=v) for k, v in counted.items()]


class OrderDetector:
    def __init__(self, engine: VisionEngine, profile: LayoutProfile,
                 config: dict[str, Any] | None = None,
                 kitchen_detector: Any | None = None):
        self.engine = engine
        self.profile = profile
        self.kitchen_detector = kitchen_detector
        cfg = config or {}
        self.confidence_threshold = float(cfg.get("confidence_threshold", 0.78))
        self.order_threshold = float(cfg.get("order_confidence_threshold", 0.82))
        # Extra sweep for order icons drawn left of the order strip. Measured on
        # 34 real frames it only ever produced sub-threshold flicker, and it
        # costs ~3x the primary pass, so it is off unless asked for.
        self.search_outside_order_roi = bool(cfg.get("search_outside_order_roi", False))
        self.tracker = TemporalTracker(
            window=int(cfg.get("temporal_window", 3)),
            min_hits=int(cfg.get("temporal_min_hits", 2)),
        )
        self._frame_index = 0
        self._customer_ids: dict[str, str] = {}
        self._next_id = 1
        self._progress_hist: dict[str, list[float]] = {}
        self.meter_config: dict[str, Any] = {
            "fill_bgr": cfg.get("deadline_fill_bgr"),
            "fill_hue": None,
            "tolerance": cfg.get("deadline_tolerance", 170),
            "min_saturation": cfg.get("deadline_min_saturation", 100),
        }

    # -------------------------------------------------------------- helpers
    def _stable_id(self, box: Box) -> str:
        """Assign a stable id to a customer card by its approximate position."""
        key = f"{box.center.x // 24}:{box.center.y // 24}"
        if key not in self._customer_ids:
            self._customer_ids[key] = f"customer_{self._next_id}"
            self._next_id += 1
        return self._customer_ids[key]

    def _slot_orders(self, order_box: Box, all_orders: list[Detection],
                     used: set[int] | None = None) -> tuple[list[str], float, list[str], list[int]]:
        """Pick the order icons belonging to this customer card.

        One icon is always claimed by nearest cost. Additional icons are only
        claimed when they sit *inside* the card (or overlap it strongly), which
        is how a multi-item card draws them — a merely nearby icon may belong
        to the neighbouring customer, so it is not stolen.
        """
        used = used or set()
        best: Detection | None = None
        best_idx: int | None = None
        best_cost = float("inf")
        inside: list[tuple[float, int, Detection]] = []
        neighbour_food = {
            (_strip(d.label, ORDER_PREFIX) or "").lower() for d in all_orders if d.box is not None
        }
        for idx, det in enumerate(all_orders):
            if det.box is None or idx in used:
                continue
            if _contains_center(order_box, det.box) or _iou_simple(order_box, det.box) > 0.15:
                cost = 0.0 + (1.0 - det.confidence)
                inside.append((cost, idx, det))
            else:
                ox, oy = order_box.center.x, order_box.center.y
                cx, cy = det.box.center.x, det.box.center.y
                dx = abs(ox - cx)
                dy = oy - cy  # positive == bubble ABOVE the card
                # `dx > w` (not 0.75w): one card spans two customers, so an icon
                # anchored in the neighbouring customer's column still belongs to
                # this card when it sits in the card's y-band.
                if dx > order_box.w or not (-order_box.h * 0.5 <= dy <= order_box.h * 4.0):
                    continue
                food = (_strip(det.label, ORDER_PREFIX) or "").lower()
                same_dish_right = food in neighbour_food and det.box.center.x >= ox
                if same_dish_right and not _same_card_box(order_box, det.box):
                    # the same dish is already claimed to the right: a second
                    # identical icon there is the same dish detected twice, not
                    # a second order.
                    continue
                cost = (dx / max(1.0, order_box.w)) + abs(dy) / max(1.0, order_box.h)
            if cost < best_cost:
                best, best_idx, best_cost = det, idx, cost
        if best is None:
            return [], 0.0, [], []
        claimed = [(best_cost, best_idx, best)] + [c for c in inside if c[1] != best_idx]
        foods: list[str] = []
        ingredients: list[str] = []
        taken: list[int] = []
        confidence = 0.0
        for cost, idx, det in sorted(claimed, key=lambda c: c[0]):
            item = _strip(det.label, ORDER_PREFIX)
            if not item:
                continue
            foods.append(item)
            ingredients.extend(det.extra.get("ingredients") or [])
            taken.append(idx)
            confidence = max(confidence, det.confidence)
        return foods, confidence, ingredients, taken

    # ----------------------------------------------------------------- main
    def detect(self, frame, img: np.ndarray | None = None) -> GameObservation:
        """Detect customers/orders/stations from a BGR image (already oriented)."""
        from .screen_capture import frame_image

        self._frame_index += 1
        if img is None:
            # Prefer the array the capture backend already decoded; re-decoding
            # the PNG costs ~0.05 s and the encode before it ~0.13 s per tick.
            img = frame_image(frame)
        h, w = img.shape[:2]
        obs = GameObservation(
            frame_index=self._frame_index,
            width=w,
            height=h,
            timestamp=getattr(frame, "timestamp", 0.0),
        )

        customers_roi = self.profile.scaled_roi("customers", w, h)
        orders_roi = self.profile.scaled_roi("orders", w, h)
        stations_roi = self.profile.scaled_roi("stations", w, h)
        timer_roi = self.profile.scaled_roi("timer", w, h)
        inventory_roi = self.profile.scaled_roi("inventory", w, h)
        shortage_roi = self.profile.scaled_roi("shortage", w, h)

        customer_hits = self.engine.detect_any(img, self._names_with_prefix("customer"), region=customers_roi) \
            if self._names_with_prefix("customer") else []
        order_names = self._names_with_prefix(ORDER_PREFIX)
        order_hits = self.engine.detect_any(img, order_names, region=orders_roi) if order_names else []
        # Bubbles can also draw outside the order strip. That second sweep costs
        # ~3x the primary one on a 1142x260 band, so it only runs when an order
        # was actually found nearby but not explained by the strip.
        if order_names and self.search_outside_order_roi and (customer_hits or order_hits):
            extras = self.engine.detect_any(img, order_names, region=_outside(customers_roi, orders_roi))
            order_hits += [d for d in extras
                           if not any(o.box and d.box and _iou_simple(o.box, d.box) > 0.5
                                      for o in order_hits)]
        station_hits = self.engine.detect_any(img, self._names_with_prefix(STATION_PREFIX), region=stations_roi) \
            if self._names_with_prefix(STATION_PREFIX) else []
        inventory_hits = self.engine.detect_any(img, self._names_with_prefix(INGREDIENT_PREFIX), region=inventory_roi) \
            if self._names_with_prefix(INGREDIENT_PREFIX) else []

        # multiscale hits can fire the same card at several scales: keep best per location.
        # IoU is a poor duplicate test across scales (a 0.9x hit only overlaps ~0.8 of a
        # 1.0x hit), so duplicates are measured by centre proximity instead.
        customer_hits = _dedupe(customer_hits, center_frac=0.45)
        station_hits = _dedupe(station_hits, center_frac=0.45)
        order_hits = _dedupe(order_hits, center_frac=0.45)
        # One dish can match several templates: `fries` and `fries_row2` are the
        # same illustration harvested twice, and `pizza` is a strict crop of what
        # `pizza_raw` also matches. Two *distinct* icons on one card must survive:
        # on a real frame stacked icons differ by ~54 px in height and
        # `order:icecream` reaches ~70 px once its cone is included, while the
        # duplicate pairs above differ by a few pixels. max_dy is therefore the
        # ceiling on a fraction-of-height allowance (see _dedupe_same_food), not a
        # value to pass as "no limit" - doing that collapsed four stacked burgers
        # into one order.
        order_hits = _dedupe_same_food(order_hits, max_dx=16, max_dy=24, max_dy_frac=0.60)
        obs.raw_detections = customer_hits + order_hits + station_hits + inventory_hits

        # ---- customers
        confirmed_customers = _dedupe(self.tracker.update("customers", customer_hits), center_frac=0.45)
        used_orders: set[int] = set()
        for det in sorted(confirmed_customers, key=lambda d: (d.box.x if d.box else 0)):
            if det.box is None or det.confidence < self.confidence_threshold:
                continue
            foods, order_conf, ingredients, took = self._slot_orders(det.box, order_hits, used_orders)
            used_orders.update(took)
            cid = self._stable_id(det.box)
            slot = OrderSlot(
                id=cid,
                order_box=det.box,
                tap_point=det.point or det.box.center,
                items=aggregate_foods(foods),
                confidence=det.confidence,
                order_confidence=order_conf,
                ingredients=[canonical_item(i) for i in ingredients],
            )
            self._read_deadline(slot, img, w, h)
            obs.customers.append(slot)
            if not foods:
                obs.warnings.append(f"{cid}: order item unknown (no order:* template matched)")
            elif order_conf < self.order_threshold:
                obs.warnings.append(f"{cid}: order confidence {order_conf:.2f} below gate")

        # Orders without a customer card (e.g. bubble-only layout) still surface.
        confirmed_orders = [d for d in order_hits
                            if d.box is not None and d.confidence >= self.order_threshold
                            and d.label.startswith(ORDER_PREFIX)]
        if not obs.customers and confirmed_orders:
            # One card can ask for several dishes: hits stacked in the same
            # column (same card) are folded into one slot, not one slot each.
            groups: list[list[Detection]] = []
            for det in sorted(confirmed_orders, key=lambda d: (d.box.x if d.box else 0,
                                                               d.box.y if d.box else 0)):
                for group in groups:
                    if any(_same_card(g, det) for g in group):
                        group.append(det)
                        break
                else:
                    groups.append([det])
            for group in groups:
                group.sort(key=lambda d: d.box.y)
                items: list[OrderItem] = []
                for det in group:
                    food = canonical_item(_strip(det.label, ORDER_PREFIX))
                    qty = int(det.extra.get("quantity", 1))
                    # A card can ask for the SAME dish several times (four burger
                    # icons on one card). Those must become one item with
                    # quantity=4, never be dropped: dropping them made the
                    # scheduler cook and serve only the first one.
                    existing = next((i for i in items if i.food == food), None)
                    if existing is not None:
                        existing.quantity += qty
                        continue
                    items.append(OrderItem(food=food, quantity=qty))
                group_boxes = [d.box for d in group if d.box is not None]
                card_box = Box.bounding(group_boxes) if group_boxes else group[0].box
                assert card_box is not None
                slot_id, drop_pt = self._resolve_column_slot(card_box, w, h)
                slot = OrderSlot(
                    id=slot_id or self._stable_id(card_box),
                    order_box=card_box,
                    tap_point=drop_pt or group[0].point or card_box.center,
                    items=items,
                    confidence=max(d.confidence for d in group),
                    order_confidence=max(d.confidence for d in group),
                )
                self._read_deadline(slot, img, w, h)
                obs.customers.append(slot)
                if drop_pt is None:
                    obs.warnings.append("no customer:* template; using order bubble as customer anchor")

        # Nothing above the gate may vanish without a trace. An icon that was
        # detected confidently but never landed on a customer card means the
        # card geometry or the thresholds are wrong, and a human must see it.
        claimed_boxes = [c.order_box for c in obs.customers]
        for det in confirmed_orders:
            if det.box is None:
                continue
            if any(box is not None and (_iou_simple(box, det.box) > 0.3 or _contains_center(box, det.box))
                   for box in claimed_boxes):
                continue
            obs.warnings.append(
                f"orphan order icon {det.label} at ({det.box.x},{det.box.y}) "
                f"conf {det.confidence:.2f} belongs to no card")
        # Below the gate the icon is neither an order nor silence: report how
        # much confidence was thrown away so thresholds can be judged later.
        near_misses = [d for d in order_hits
                       if d.box is not None and self.order_threshold * 0.85 <= d.confidence
                       < self.order_threshold and d.label.startswith(ORDER_PREFIX)]
        for det in near_misses:
            box = det.box
            assert box is not None
            obs.warnings.append(
                f"order icon {det.label} at ({box.x},{box.y}) "
                f"conf {det.confidence:.2f} below gate {self.order_threshold:.2f}")

        # ---- stations
        for det in station_hits:
            if det.box is None or det.confidence < self.confidence_threshold:
                continue
            name = _strip(det.label, STATION_PREFIX)
            # progress bar: an explicit `progress:<station>` box wins, otherwise the
            # bar is assumed to sit inside the station tile
            bar_box = self.profile.anchors.get(f"progress:{name}")
            if bar_box is not None:
                bar_box = self.profile.scaled(bar_box, w, h)
            reading = self.engine.measure_progress_station(img, det.box, bar_box)
            product = None
            for prod in self.engine.detect_any(img, self._names_with_prefix(PRODUCT_PREFIX), region=det.box):
                if prod.confidence >= self.confidence_threshold:
                    product = _strip(prod.label, PRODUCT_PREFIX)
                    break
            slot = StationSlot(
                id=name,
                open_point=det.point or det.box.center,
                box=det.box,
                state="unknown",
                progress=reading.ratio,
                progress_confidence=reading.confidence,
                product=product,
                confidence=det.confidence,
            )
            history = self._progress_hist.setdefault(name, [])
            history.append(reading.ratio)
            if len(history) > 8:
                history.pop(0)
            slot.state = self._station_state(slot, history, reading)
            obs.stations.append(slot)

        # ---- shortages (the "Bahan tidak tersedia: <item>" banner)
        # Detected by template, never by OCR guess: `shortage:<ingredient>` when
        # the banner template names the ingredient, `shortage:any` when it cannot.
        shortage_names = self._names_with_prefix(SHORTAGE_PREFIX)
        shortage_hits = self.engine.detect_any(img, shortage_names, region=shortage_roi) \
            if shortage_names else []
        names = {_strip(d.label, SHORTAGE_PREFIX) for d in shortage_hits
                 if d.confidence >= self.confidence_threshold}
        obs.shortages = sorted(n for n in names if n != "any")
        if "any" in names and not obs.shortages:
            obs.shortages = ["unknown"]
        if obs.shortages:
            obs.warnings.append(f"ingredient shortage banner: {', '.join(obs.shortages)}")

        # ---- inventory / ready items
        obs.inventory = sorted({canonical_item(d.label.split(INGREDIENT_PREFIX, 1)[1]) for d in inventory_hits
                                if d.confidence >= self.confidence_threshold})
        station_products = {canonical_item(s.product) for s in obs.stations if s.product}
        # A `product:*` sweep with no `product:*` templates cannot return a
        # detection, but calling `detect_any` anyway still grey-converts the whole
        # 1612x720 frame first — measured 0.33 ms p50 per tick (p95 0.43 ms) for a
        # sweep that structurally cannot find anything. Small, but free to remove.
        product_names = self._names_with_prefix(PRODUCT_PREFIX)
        outside = [d for d in self.engine.detect_any(img, product_names)
                   if d.confidence >= self.confidence_threshold
                   and not any(s.box and d.box and _iou_simple(s.box, d.box) > 0.4 for s in obs.stations)] \
            if product_names else []
        obs.ready_items = sorted(station_products | {canonical_item(_strip(d.label, PRODUCT_PREFIX))
                                                      for d in outside})

        # ---- calibrated kitchen stations & ready pickup points (optional)
        if self.kitchen_detector is not None:
            ksnap = self.kitchen_detector.detect(img)
            if ksnap.in_kitchen:
                existing_ids = {s.id for s in obs.stations}
                for st in ksnap.stations:
                    if st.id not in existing_ids:
                        obs.stations.append(st)
                        existing_ids.add(st.id)
                merged_ready = set(obs.ready_items) | {canonical_item(r) for r in ksnap.ready_items}
                obs.ready_items = sorted(merged_ready)
                obs.ready_sources = dict(ksnap.ready_sources)
                obs.recreate_sequences = dict(getattr(ksnap, "recreate_sequences", {}) or {})

        # ---- timer (only if a bar ROI exists)
        if not timer_roi.is_empty() and not self._is_full(timer_roi):
            reading = self.engine.measure_progress(img, timer_roi)
            obs.timer_ratio = reading.ratio
            obs.timer_confidence = reading.confidence
        return obs

    def _resolve_column_slot(self, card_box: Box, width: int, height: int) -> tuple[str | None, Point | None]:
        """Match an order card box to a calibrated ``serve_drop:*`` customer column."""
        scale_x = width / 1612.0 if width > 0 else 1.0
        lo = 60.0 * scale_x
        hi = 175.0 * scale_x
        ideal = 110.0 * scale_x
        best_dist = float("inf")
        best_res: tuple[str, Point] | None = None
        for key, anchor in self.profile.anchors.items():
            if not key.startswith("serve_drop:"):
                continue
            scaled = self.profile.scaled(anchor, width, height)
            drop_pt = scaled.center
            dx = card_box.center.x - drop_pt.x
            if lo <= dx <= hi:
                dist = abs(dx - ideal)
                if dist < best_dist:
                    best_dist = dist
                    suffix = key.split(":", 1)[1]
                    best_res = (f"customer_{suffix}", drop_pt)
        return best_res if best_res is not None else (None, None)

    def _read_deadline(self, slot: OrderSlot, img, width: int, height: int) -> None:
        """Read the deadline meter on the card's left edge when it is configured.

        The meter box is a profile anchor `deadline:<customer_hint>` or the
        template override `deadline_box`; without one we leave the field empty
        rather than guessing a geometry for every possible card layout.
        """
        box = None
        if f"deadline:{slot.id}" in self.profile.anchors:
            box = self.profile.scaled(self.profile.anchors[f"deadline:{slot.id}"], width, height)
        if box is None:
            scale_x = width / 1612.0 if width > 0 else 1.0
            lo = 10.0 * scale_x
            hi = 95.0 * scale_x
            ideal = 30.0 * scale_x
            best_dist = float("inf")
            for key, anchor in self.profile.anchors.items():
                if not key.startswith("deadline:slot_"):
                    continue
                scaled = self.profile.scaled(anchor, width, height)
                dx = slot.order_box.center.x - scaled.center.x
                if lo <= dx <= hi and abs(dx - ideal) < best_dist:
                    best_dist = abs(dx - ideal)
                    box = scaled
        if box is None:
            for key in ("deadline:any", "deadline"):
                if key in self.profile.anchors:
                    box = self.profile.scaled(self.profile.anchors[key], width, height)
                    break
        if box is None or img is None:
            return
        cfg = self.meter_config
        reading = read_vertical_meter(img, box, fill_bgr=cfg.get("fill_bgr"),
                                      fill_hue=cfg.get("fill_hue"),
                                      tolerance=cfg.get("tolerance", 70),
                                      min_saturation=cfg.get("min_saturation", 90))
        if not reading.usable and cfg.get("fill_bgr") is not None:
            # Urgent "Tergesa" customer cards use a red bar instead of green.
            red = read_vertical_meter(img, box, fill_hue=(170, 10),
                                       min_saturation=140, min_value=140)
            if red.usable and red.fill >= 0.16:
                reading = red
        if reading.usable:
            slot.deadline_fill = reading.fill
            slot.deadline_confidence = reading.confidence

    def reset_stations(self) -> None:
        """Forget per-station fill history (call after a resync/recovery)."""
        self._progress_hist.clear()

    # --------------------------------------------------------------- helpers
    def _names_with_prefix(self, prefix: str) -> list[str]:
        """Only semantic names of the form `<prefix><something>`.

        Loose file names (e.g. `customer_card`, `button_mulai`) are never treated
        as semantic labels: a template must be explicitly tagged through its
        sidecar `.json` name to participate in a detection class.
        """
        if not prefix.endswith(":"):
            if prefix not in {"customer"}:
                return []
            return [n for n in self.engine.library.names() if n == "customer"]
        return [n for n in self.engine.library.names() if n.startswith(prefix) and len(n) > len(prefix)]

    def _station_state(self, slot: StationSlot, history: list[float], reading) -> str:
        """Station state from the calibrated bar *or* from fill movement between frames.

        A single low-contrast reading is ambiguous (empty vs full), so the
        reader reports `empty`/`filled` with a confidence and this method defers
        to the trend across frames when the reading is not trustworthy. Unknown
        stays unknown — the scheduler will not touch a station it cannot read.
        """
        if slot.product:
            return "ready"
        if reading.method in {"filled", "empty"}:
            # explicit binary reading from a calibrated bar
            if reading.confidence >= 0.7:
                return "ready" if reading.method == "filled" else "idle"
            if len(history) >= 3 and max(history) - min(history) < 0.05:
                return "ready" if history[-1] >= 0.5 else "idle"
            return "unknown"
        if reading.method == "flat" and len(history) >= 3 and max(history) - min(history) < 0.05:
            # a bar that stays uniformly dark and unchanged across frames is empty
            return "idle"
        trend = (history[-1] - history[0]) if len(history) >= 2 else 0.0
        if reading.confidence >= 0.5:
            if reading.ratio >= 0.97:
                return "ready"
            if reading.ratio > 0.03 or len(history) < 3:
                return "busy"
            return "idle"
        if trend >= 0.08:
            return "ready" if reading.ratio >= 0.95 else "busy"
        if len(history) >= 4 and trend < 0.02:
            return "idle"
        return "unknown"

    def _is_full(self, box: Box) -> bool:
        return box.x == 0 and box.y == 0 and box.w == 0 and box.h == 0


def _outside(outer: Box, inner: Box) -> Box:
    """The part of `outer` to the left of `inner` (order strip sits at the right)."""
    if inner.x <= outer.x:
        return outer
    return Box(outer.x, outer.y, inner.x - outer.x, outer.h)


def _same_card(a: Detection, b: Detection) -> bool:
    """True when two order icons are drawn on the same customer card.

    Two layouts exist: one card can carry several stacked icons (real frames:
    cards are ~247 px wide, icons share a column and sit ~60 px apart), and a
    bubble-only layout draws one icon per customer in a strict left-to-right row
    (synthetic frames: 210 px apart, same y, small icons). Same column, or same
    row within one card width, means same card — never a neighbour's card.
    """
    if a.box is None or b.box is None:
        return False
    return _same_card_box(a.box, b.box)


def _same_card_box(a: Box, b: Box) -> bool:
    same_col = abs(a.center.x - b.center.x) <= 24
    same_row = abs(a.center.y - b.center.y) <= max(12, 0.3 * min(a.h, b.h)) \
        and abs(a.center.x - b.center.x) <= max_card_width(a, b)
    return same_col or same_row


def max_card_width(*boxes: Box) -> float:
    """Widest plausible single card implied by the icons themselves (>= 140 px)."""
    return max([140.0] + [2.5 * b.w for b in boxes])


def _dedupe_same_food(detections: list[Detection], max_dx: int = 80, max_dy: int = 20,
                      max_dy_frac: float = 0.45) -> list[Detection]:
    """Collapse hits that describe the *same dish* on the same card row.

    A dish can be matched by more than one template (`fries`/`fries_row2` are the
    same illustration harvested from two menu scroll positions; `pizza` is a crop
    of `pizza_raw`). Without this, one icon on one card becomes two orders.
    Hits are grouped by `canonical_item` and only merged when both the box
    centres and the box edges line up, so genuinely different dishes — even
    stacked rows on the same card — are never collapsed.
    """
    kept: list[Detection] = []
    for det in sorted(detections, key=lambda d: d.confidence, reverse=True):
        if det.box is None:
            kept.append(det)
            continue
        food = canonical_item(_strip(det.label, ORDER_PREFIX))
        twin = None
        for prev in kept:
            if prev.box is None or canonical_item(_strip(prev.label, ORDER_PREFIX)) != food:
                continue
            dx = abs(prev.box.center.x - det.box.center.x)
            dy = abs(prev.box.center.y - det.box.center.y)
            dw = abs(prev.box.w - det.box.w)
            dh = abs(prev.box.h - det.box.h)
            # `max_dy` is a CEILING on the vertical allowance, not a candidate
            # value: the allowance is the fraction of the box height, capped by
            # max_dy. Using max() here let a caller pass a huge max_dy and switch
            # the vertical test off entirely - four burger icons stacked on one
            # card (same x, dy 40 px) then collapsed into a single order, which is
            # the reported "only the first burger is served" bug.
            dy_limit = min(max_dy_frac * min(prev.box.h, det.box.h), max_dy)
            if dx <= max_dx and dy <= dy_limit and dw <= max_dx and dh <= max_dy:
                twin = prev
                break
        if twin is None:
            kept.append(det)
    return kept


def _dedupe(detections: list[Detection], center_frac: float = 0.45) -> list[Detection]:
    """Collapse duplicate hits of the same label whose centres nearly coincide.

    `center_frac` is the max centre distance, expressed as a fraction of the
    smaller box side, for two hits to count as the same object.
    """
    kept: list[Detection] = []
    for det in sorted(detections, key=lambda d: d.confidence, reverse=True):
        if det.box is None:
            continue
        dup = False
        for k in kept:
            if k.label != det.label or k.box is None:
                continue
            limit = center_frac * min(k.box.w, k.box.h, det.box.w, det.box.h)
            dx = abs(k.box.center.x - det.box.center.x)
            dy = abs(k.box.center.y - det.box.center.y)
            if dx <= limit and dy <= limit:
                dup = True
                break
        if not dup:
            kept.append(det)
    return kept


def _strip(label: str, prefix: str) -> str:
    return label[len(prefix):] if label.startswith(prefix) else label


def _contains_center(outer: Box, inner: Box) -> bool:
    c = inner.center
    return outer.x <= c.x < outer.x2 and outer.y <= c.y < outer.y2


def _iou_simple(a: Box, b: Box) -> float:
    x1 = max(a.x, b.x); y1 = max(a.y, b.y)
    x2 = min(a.x2, b.x2); y2 = min(a.y2, b.y2)
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if inter == 0:
        return 0.0
    return inter / float(a.area + b.area - inter)

