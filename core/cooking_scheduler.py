"""Deterministic cooking scheduler: the primary decision maker.

It works on the `GameObservation` produced by the vision pipeline and emits
`Action` objects. Two layers:

    Planner   – pure function: observation + world state -> Action
    Scheduler – adds per-station/per-customer bookkeeping, cooldowns, and
                double-tap / double-serve / repeated-failure protection.

Priorities (strict order, matching the spec):
    1. never let food burn / never start something we cannot finish
    2. serve ready food before the customer leaves
    3. rescue orders close to their deadline
    4. use idle stations
    5. optionally anticipate (only when safe)
    6. never repeat an action that did not work

Everything here is derived from observations. A station is only used when the
recipe names it, a locked/unknown station is never used, and a shortage the
game reported is honoured until the evidence behind it could plausibly change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .order_detector import GameObservation, OrderSlot, StationSlot, canonical_item
from .recipe_engine import Recipe, RecipeBook

ACTION_TYPES = {
    "COLLECT_READY_ITEM",
    "START_COOKING",
    "ASSEMBLE_ORDER",
    "SERVE_CUSTOMER",
    "SELECT_INGREDIENT",
    "WAIT",
    "REOBSERVE",
}

REASON_CODES = {
    "burn_prevention": 1,
    "serve_ready": 2,
    "deadline_rescue": 3,
    "opening_prep": 3,
    "idle_station": 4,
    "anticipate": 5,
    "dedupe": 6,
    "no_action": 6,
}

# Only these states may receive a new cooking action.
USABLE_STATION_STATES = {"idle"}


def station_family(station_id: str) -> str:
    """`oven_2` -> `oven`: slot ids share their machine family by prefix."""
    return str(station_id).split("_", 1)[0]


# Dispenser taps that only add a topping to a pizza base, with the ingredient the
# banner names when that topping has run out. Measured on the 2026-11-23 round:
# 16 of 166 taps went to these two coordinates while the game was displaying
# "Bahan tidak tersedia: Sosis, Bawang", because the kitchen detector cannot see
# that the dispensers are empty and kept emitting them.
TOPPING_TAPS: dict[tuple[int, int], str] = {
    (682, 388): "bawang",   # onion
    (682, 464): "sosis",    # sausage
}

#: How long a START_COOKING suppresses a repeat cook for the same dish, in
#: ADDITION to the station's `job_eta`. The measured ETA is a lower bound on
#: cooking time, not a completion signal: the kitchen detector emits
#: `job_eta=0.25` for the oven, so a 0.25 s ETA used to expire a job while the
#: oven was still full and let the planner re-cook pizza ~0.4 s after the
#: previous burst (8 pizza cooks / 16 duplicate topping taps in one round).
#: A station that is genuinely empty is still free to cook, because
#: `_pick_station` only accepts `idle`/empty stations.
COOK_MIN_HOLD_SECONDS = 6.0


def _shortage_keys(shortages) -> set[str]:
    """Comparable tokens for a shortage list (alias-mapped, lowercased)."""
    from .order_detector import canonical_item

    keys: set[str] = set()
    for name in shortages or ():
        low = str(name).strip().lower()
        if not low:
            continue
        keys.add(low)
        keys.add(canonical_item(low))
    return keys


def strip_shortage_taps(points, shortages):
    """Drop topping-dispenser taps whose ingredient the game says is unavailable.

    Returns `(kept_points, dropped_labels)`. Only the two measured dispenser
    coordinates are considered, so a station's own product taps are never
    removed by a same-named shortage.
    """
    if points is None:
        return points, []
    down = _shortage_keys(shortages)
    if not down:
        return points, []

    kept, dropped = [], []
    for pt in points:
        xy = pt.as_tuple() if hasattr(pt, "as_tuple") else tuple(pt)
        label = TOPPING_TAPS.get((int(xy[0]), int(xy[1])))
        if label is not None and _shortage_keys([label]) & down:
            dropped.append(label)
            continue
        kept.append(pt)
    return kept, dropped


@dataclass
class Action:
    type: str
    target_id: str | None = None
    item: str | None = None
    station: str | None = None
    customer: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    priority: int = 9
    confidence: float = 1.0

    def key(self) -> str:
        return f"{self.type}:{self.target_id or self.station or self.customer or self.item or '-'}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "target_id": self.target_id,
            "item": self.item,
            "station": self.station,
            "customer": self.customer,
            "reason": self.reason,
            "priority": self.priority,
            "confidence": round(self.confidence, 3),
            "params": self.params,
        }


class WorldState:
    """Rolling belief about what we started, delivered, and what keeps failing."""

    def __init__(self):
        self.station_jobs: dict[str, dict[str, Any]] = {}
        self.served: dict[tuple[str, str], float] = {}
        self.delivered: dict[str, dict[str, int]] = {}
        self.blocked_until: dict[str, float] = {}
        self.blocked_reason: dict[str, str] = {}
        self.shortages: list[str] = []
        self.opening_attempts: dict[str, int] = {}
        self.total_served: dict[str, int] = {}

    # ---------------------------------------------------------------- jobs
    def mark_job(self, station: str, item: str, now: float, eta: float | None = None) -> None:
        self.station_jobs[station] = {"item": item, "started": now, "eta": eta, "finished": False}

    def clear_job(self, station: str) -> None:
        self.station_jobs.pop(station, None)

    def job_for(self, station: str) -> dict[str, Any] | None:
        return self.station_jobs.get(station)

    def busy_stations(self, now: float | None = None) -> list[str]:
        return [
            s for s, j in self.station_jobs.items()
            if j.get("alive", True) and not j.get("finished")
            and not (j.get("eta") is not None and now is not None and now >= j["eta"])
        ]

    # ------------------------------------------------------------ delivery
    def note_delivered(self, customer: str, item: str | None, now: float) -> None:
        if not item:
            return
        counts = self.delivered.setdefault(customer, {})
        counts[item] = counts.get(item, 0) + 1
        self.served[(customer, item)] = now
        self.total_served[item] = self.total_served.get(item, 0) + 1

    def delivered_count(self, customer: str, item: str) -> int:
        return self.delivered.get(customer, {}).get(item, 0)

    def recently_served(self, customer: str, now: float, window: float,
                        item: str | None = None) -> bool:
        if item is not None:
            ts = self.served.get((customer, item))
            return ts is not None and (now - ts) < window
        return any(cid == customer and (now - ts) < window
                   for (cid, _), ts in self.served.items())

    def clear_customer(self, customer: str) -> None:
        self.delivered.pop(customer, None)
        for key in [key for key in self.served if key[0] == customer]:
            self.served.pop(key, None)

    def prune_customers(self, active_ids: set[str]) -> None:
        """Forget delivery/dedupe state for customers no longer present."""
        for cid in [k for k in self.delivered if k not in active_ids]:
            self.delivered.pop(cid, None)
        for key in [k for k in self.served if k[0] not in active_ids]:
            self.served.pop(key, None)

    # --------------------------------------------------------------- blocks
    def block(self, key: str, now: float, seconds: float, reason: str) -> None:
        self.blocked_until[key] = now + max(0.0, seconds)
        self.blocked_reason[key] = reason

    def is_blocked(self, key: str, now: float) -> bool:
        until = self.blocked_until.get(key)
        if until is None:
            return False
        if now >= until:
            self.blocked_until.pop(key, None)
            self.blocked_reason.pop(key, None)
            return False
        return True

    def note_shortages(self, shortages: list[str]) -> bool:
        """Return True when the reported shortage set changed (new evidence)."""
        if list(shortages) != list(self.shortages):
            self.shortages = list(shortages)
            return True
        return False

    def observation_summary(self) -> dict[str, Any]:
        return {k: v for k, v in self.station_jobs.items()}


class Planner:
    OPENING_PREP_PLAN: tuple[tuple[str, str], ...] = (
        ("soda", "soda"),
        ("icecream", "icecream"),
        ("grill", "burger"),
        ("plateprep", "burger"),
        ("fryer_chicken", "chicken"),
        ("fryer_fries", "fries"),
        ("oven", "pizza"),
    )
    OPENING_TOPUP_STATIONS: frozenset[str] = frozenset({"soda", "icecream", "grill", "plateprep"})

    def __init__(self, recipes: RecipeBook, config: dict[str, Any] | None = None,
                 require_validated: bool = True):
        cfg = config or {}
        self.recipes = recipes
        self.require_validated = require_validated
        self.deadline_margin = float(cfg.get("min_deadline_margin_seconds", 1.2))
        self.max_parallel_orders = int(cfg.get("max_parallel_orders", 4))
        self.serve_dedupe_window = float(cfg.get("serve_dedupe_window_seconds", 4.0))
        # How many customers one SERVE_CUSTOMER action may hand food to. The
        # detector already reads all three cards from one frame; batching keeps
        # the third customer from waiting through two extra captures.
        self.max_serves_per_batch = max(1, int(cfg.get("max_serves_per_batch", 3)))
        self.retry_backoff_seconds = float(cfg.get("retry_backoff_seconds", 12.0))
        self.opening_prep = bool(cfg.get("opening_prep", False))
        self.opening_urgent_deadline = float(cfg.get("opening_urgent_deadline", 0.35))
        self.proactive_prep = bool(cfg.get("proactive_prep", False))
        # A card this close to empty is written off; the fraction is not seconds.
        self.deadline_abandon_below = float(cfg.get("deadline_abandon_below", 0.05))
        # Filled from verified shop observations only (core/shop_state.py).
        self.max_customers: int | None = None
        self.round_seconds: float | None = None
        self.station_capacity: dict[str, int] = {}
        self.unlocked_foods: set[str] | None = None
        self.capacity_mismatch: int | None = None

    # ------------------------------------------------------------- constraints
    def apply_constraints(self, constraints: Any | None) -> None:
        """Adopt a `shop_state.CookConstraints` without importing it.

        Duck-typed on purpose: shop intelligence is optional and must never be
        a hard dependency of the scheduler.
        """
        if constraints is None:
            return
        self.max_customers = getattr(constraints, "max_customers", None)
        self.round_seconds = getattr(constraints, "round_seconds", None)
        self.station_capacity = dict(getattr(constraints, "station_capacity", {}) or {})
        foods = getattr(constraints, "unlocked_foods", None)
        self.unlocked_foods = set(foods) if foods is not None else None

    def _capacity_for(self, station_id: str) -> int | None:
        family = station_family(station_id)
        return self.station_capacity[family] if family in self.station_capacity else \
            self.station_capacity.get(station_id)

    # ------------------------------------------------------------------ main
    def plan(self, obs: GameObservation, state: WorldState, now: float | None = None,
             deadline_hint: dict[str, float] | None = None,
             session_remaining: float | None = None) -> Action:
        now = now or 0.0
        deadlines = deadline_hint or {}
        if session_remaining is None:
            session_remaining = self.round_seconds
        state.note_shortages(obs.shortages)
        self.capacity_mismatch = None
        if self.max_customers is not None and len(obs.customers) > self.max_customers:
            # Gameplay observation always wins over a stale shop reading; record it.
            self.capacity_mismatch = len(obs.customers) - self.max_customers

        # 1. Stop food burning: anything fully cooked or flagged ready gets collected first.
        ready_stations = [
            s for s in obs.stations
            if s.state == "ready" and s.confidence >= 0.7
            and not state.is_blocked(f"COLLECT_READY_ITEM:{s.id}", now)
        ]
        if ready_stations:
            return self._collect_ready_action(ready_stations)

        # 2. Serve a customer whose food is ready.
        best_serve = self._pick_serve(obs, state, now, deadlines, session_remaining=session_remaining)
        if best_serve is not None:
            return best_serve

        # Opening stock is background work. If customers already wait, cook for
        # their most urgent missing dish before filling stations speculatively.
        # Starting only one targeted job still preserves multi-station capacity
        # without letting a full opening burst monopolize the round.
        has_outstanding_orders = any(
            entry.outstanding > state.delivered_count(customer.id, entry.food)
            for customer in obs.customers
            for entry in customer.items
            if self._food_available(entry.food)
        )
        if self.opening_prep and not has_outstanding_orders \
                and (session_remaining is None or session_remaining > 15.0):
            opening = self._opening_action(obs, state, now, session_remaining)
            if opening is not None:
                return opening

        # 3. Deadline rescue: start cooking for the most urgent order if a station is free.
        for customer, food in self._orders_by_urgency(obs, deadlines):
            action = self._cook_action(customer, food, obs, state, now,
                                       reason="deadline_rescue", priority=3,
                                       session_remaining=session_remaining)
            if action is not None:
                return action

        # 4. Use idle stations for any outstanding order.
        if len(state.busy_stations(now)) < self.max_parallel_orders:
            for customer, food in self._orders_by_urgency(obs, deadlines):
                action = self._cook_action(customer, food, obs, state, now,
                                           reason="idle_station", priority=4,
                                           session_remaining=session_remaining)
                if action is not None:
                    return action

        # 5. Anticipate when proactive_prep is enabled and round time remains.
        # Pass 1 fills every dish with zero ready stock; Pass 2 tops up partially
        # empty stations. The dish order is demand-driven, not a fixed list: a
        # measured two-round sample of this event build requested
        # burger(30) > pizza(20) > icecream(12) > soda(11) > chicken(10) >
        # fries(7), while the old hardcoded order put pizza LAST. With step 4
        # already consuming every outstanding order, a fixed order meant pizza
        # was only stocked when it happened to be the last idle station, so the
        # oven sat empty (measured: 83% of the round, longest gap 72 s) and each
        # pizza request had to start a fresh cook.
        if self.proactive_prep and (session_remaining is None or session_remaining > 8.0):
            ready_set = {canonical_item(r) for r in obs.ready_items}
            for allow_topup in (False, True):
                for food in self._stock_order(obs, state):
                    if (not allow_topup and food in ready_set) or not self._food_available(food):
                        continue
                    recipe = self.recipes.get(food)
                    if recipe is None or (self.require_validated and not recipe.validated):
                        continue
                    if session_remaining is not None and recipe.duration_hint and \
                            session_remaining * 0.9 < recipe.duration_hint:
                        continue
                    if self._already_cooking(food, state, now):
                        continue
                    station = self._pick_station(obs, state, now, recipe)
                    if station is None:
                        continue
                    key = f"START_COOKING:{station.id}:{food}"
                    if state.is_blocked(key, now):
                        continue
                    params = ({"job_eta": station.job_eta}
                              if getattr(station, "job_eta", None) is not None else {})
                    return Action("START_COOKING", target_id=f"station:{station.id}", item=food,
                                  station=station.id, customer=None, reason="anticipate",
                                  priority=5, confidence=station.confidence, params=params)

        # Nothing to do this tick. The reason must say so: this branch is the
        # plan's fallthrough, not a dedupe. Labelling it "dedupe" made a 14.71 s
        # stall of 59 identical WAITs in the 2026-11-23 round read like a
        # duplicate-suppression bug instead of "no action was available".
        return Action("WAIT", reason="no_action", priority=6)

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _collect_ready_action(stations: list[StationSlot]) -> Action:
        """Collect all ready stations, batching 2+ multi-tap stations into one interleaved burst."""
        with_seq = [s for s in stations if getattr(s, "tap_sequence", None)]
        if len(stations) == 1 or len(with_seq) < 2:
            s = stations[0]
            return Action("COLLECT_READY_ITEM", target_id=f"station:{s.id}",
                          station=s.id, item=s.product,
                          reason="burn_prevention", priority=1)
        collects: list[tuple[int, int]] = []
        reloads: list[list[tuple[int, int]]] = []
        for s in with_seq:
            pts = [p.as_tuple() for p in s.tap_sequence]
            if len(pts) >= 2:
                tail = pts[-1]
                collects.extend(p for p in pts if p != tail)
                rel = [p for p in pts if p == tail]
                if rel:
                    reloads.append(rel)
            else:
                collects.extend(pts)
        # Longest reload queue first so repeats on the same raw drawer stay spaced apart.
        reloads.sort(key=len, reverse=True)
        combined = list(collects)
        while any(reloads):
            for q in reloads:
                if q:
                    combined.append(q.pop(0))
        first = with_seq[0]
        return Action(
            "COLLECT_READY_ITEM",
            target_id=f"station:{first.id}",
            station=first.id,
            item=first.product,
            reason="burn_prevention",
            priority=1,
            params={"stations": [s.id for s in with_seq], "tap_sequence": combined},
        )

    def _eligible_opening_station(
        self,
        obs: GameObservation,
        state: WorldState,
        now: float,
        session_remaining: float | None,
        by_id: dict[str, StationSlot],
        station_id: str,
        food: str,
    ) -> StationSlot | None:
        if not self._food_available(food):
            return None
        recipe = self.recipes.get(food)
        if recipe is None or (self.require_validated and not recipe.validated):
            return None
        if session_remaining is not None and recipe.duration_hint and \
                session_remaining * 0.9 < recipe.duration_hint:
            return None
        station = by_id.get(station_id)
        if station is None or station.confidence < 0.7 or station.state not in USABLE_STATION_STATES:
            return None
        if not self._station_compatible(station.id, recipe.stations):
            return None
        job = state.station_jobs.get(station.id)
        if job and not job.get("finished"):
            eta = job.get("eta")
            if eta is None or now < eta:
                return None
        if not self._capacity_allows(station.id, obs, state):
            return None
        if state.is_blocked(f"START_COOKING:{station.id}:{food}", now):
            return None
        return station

    @staticmethod
    def _interleave_opening_burst(
        entries: list[tuple[str, str, StationSlot]],
    ) -> list[tuple[int, int]]:
        """Interleave multi-station opening taps across waves to eliminate cooldown stalls."""
        pts_by_id = {
            sid: [p.as_tuple() for p in st.tap_sequence]
            for sid, _, st in entries
        }
        pp_pts = pts_by_id.pop("plateprep", [])
        bun_end = 0
        while bun_end < len(pp_pts) and pp_pts[bun_end] == pp_pts[0]:
            bun_end += 1
        bun_pts, veg_pts = pp_pts[:bun_end], pp_pts[bun_end:]

        ov_pts = pts_by_id.pop("oven", [])
        ov_wave12, ov_pizza3 = ov_pts[:6], ov_pts[6:]

        soda_pts = pts_by_id.pop("soda", [])
        ice_pts = pts_by_id.pop("icecream", [])
        grill_pts = pts_by_id.pop("grill", [])
        fc_pts = pts_by_id.pop("fryer_chicken", [])
        ff_pts = pts_by_id.pop("fryer_fries", [])
        aux_pts = fc_pts + ff_pts + ov_wave12

        burst: list[tuple[int, int]] = []
        while any((soda_pts, ice_pts, grill_pts, bun_pts, aux_pts)):
            for q in (soda_pts, ice_pts, grill_pts, bun_pts):
                if q:
                    burst.append(q.pop(0))
            for _ in range(2):
                if aux_pts:
                    burst.append(aux_pts.pop(0))
        burst.extend(veg_pts)
        burst.extend(ov_pizza3)
        for leftover in pts_by_id.values():
            burst.extend(leftover)
        return burst

    def _opening_action(self, obs: GameObservation, state: WorldState, now: float,
                        session_remaining: float | None) -> Action | None:
        """Stock opening stations in one interleaved burst or fall back to single-station top-up."""
        if any(
            c.deadline_fill is not None
            and c.deadline_confidence >= 0.5
            and c.deadline_fill <= self.opening_urgent_deadline
            for c in obs.customers
        ):
            return None
        by_id = {s.id: s for s in obs.stations}

        # Pass 0: combine all eligible unattempted stations when 2+ expose tap_sequence.
        eligible: list[tuple[str, str, StationSlot]] = []
        for station_id, food in self.OPENING_PREP_PLAN:
            if state.opening_attempts.get(station_id, 0) > 0:
                continue
            station = self._eligible_opening_station(
                obs, state, now, session_remaining, by_id, station_id, food
            )
            if station is not None:
                eligible.append((station_id, food, station))
        if eligible:
            burst_entries = [e for e in eligible if getattr(e[2], "tap_sequence", None)]
            if len(burst_entries) >= 2:
                burst = self._interleave_opening_burst(burst_entries)
                first_sid, first_food, first_st = burst_entries[0]
                return Action(
                    "START_COOKING",
                    target_id=f"station:{first_sid}",
                    item=first_food,
                    station=first_sid,
                    customer=None,
                    reason="opening_prep",
                    priority=3,
                    confidence=min(st.confidence for _, _, st in burst_entries),
                    params={
                        "job_eta": first_st.job_eta,
                        "stations": [sid for sid, _, _ in burst_entries],
                        "station_items": [
                            (sid, food, getattr(st, "job_eta", None))
                            for sid, food, st in burst_entries
                        ],
                        "tap_sequence": burst,
                    },
                )
            first_sid, first_food, first_st = eligible[0]
            params = ({"job_eta": first_st.job_eta}
                      if getattr(first_st, "job_eta", None) is not None else {})
            return Action("START_COOKING", target_id=f"station:{first_sid}", item=first_food,
                          station=first_sid, customer=None, reason="opening_prep",
                          priority=3, confidence=first_st.confidence, params=params)

        # Pass 1: one-time retry for top-up stations still idle with zero served dishes.
        for station_id, food in self.OPENING_PREP_PLAN:
            if station_id not in self.OPENING_TOPUP_STATIONS:
                continue
            if state.total_served.get(food, 0) != 0 or state.opening_attempts.get(station_id, 0) != 1:
                continue
            station = self._eligible_opening_station(
                obs, state, now, session_remaining, by_id, station_id, food
            )
            if station is not None:
                params = ({"job_eta": station.job_eta}
                          if getattr(station, "job_eta", None) is not None else {})
                return Action("START_COOKING", target_id=f"station:{station.id}", item=food,
                              station=station.id, customer=None, reason="opening_prep",
                              priority=3, confidence=station.confidence, params=params)
        return None

    def _pick_serve(self, obs: GameObservation, state: WorldState, now: float,
                    deadlines: dict[str, float] | None = None,
                    session_remaining: float | None = None) -> Action | None:
        """Hand ready food to every customer that can be served right now.

        One action carries the whole batch (`params["serves"]`): the executor
        drags each pair and verifies them together. Ordering is most-urgent
        first, and each customer gets at most one serve per batch, because the
        batch is verified from a single after-frame and a second drag to the
        same card cannot be checked in between.
        """
        deadlines = deadlines or {}
        serves: list[dict[str, Any]] = []
        allocated: dict[str, int] = {}
        first_confidence = 1.0
        for customer in sorted(obs.customers, key=lambda c: (deadlines.get(c.id, 1e9), c.id)):
            if len(serves) >= self.max_serves_per_batch:
                break
            if not customer.items:
                continue
            for entry in customer.items:
                outstanding = entry.outstanding
                already = state.delivered_count(customer.id, entry.food)
                if outstanding <= already:
                    continue
                if state.recently_served(customer.id, now, self.serve_dedupe_window,
                                         item=entry.food):
                    continue
                if not self._food_available(entry.food):
                    continue
                is_ready, source = self._next_ready_source(obs, entry.food, allocated)
                if not is_ready:
                    continue
                key = f"SERVE_CUSTOMER:{customer.id}:{entry.food}"
                if state.is_blocked(key, now):
                    continue
                allocated[entry.food] = allocated.get(entry.food, 0) + 1
                if not serves:
                    first_confidence = customer.confidence
                serves.append({"customer": customer.id, "item": entry.food,
                               "source": source})
                break
        if not serves:
            return None
        first = serves[0]
        params: dict[str, Any] = {}
        if session_remaining is not None and session_remaining < 4.0:
            params["skip_recreate"] = True
        if len(serves) > 1:
            params["serves"] = serves
        return Action("SERVE_CUSTOMER", target_id=first["customer"], customer=first["customer"],
                      item=first["item"], reason="serve_ready", priority=2,
                      confidence=first_confidence, params=params)

    @staticmethod
    def _next_ready_source(obs: GameObservation, food: str,
                           allocated: dict[str, int]) -> tuple[bool, tuple[int, int] | None]:
        """Claim the next visible unit of `food`, or say there is none.

        `ready_sources` holds one point per finished dish on the counter, so the
        list length is the number of units that can be picked up. A dish the
        detector marks ready without a point can still be served once through
        the calibrated anchor, but never twice: the second drag would lift air.
        """
        used = allocated.get(food, 0)
        for name in (food, canonical_item(food)):
            points = (obs.ready_sources or {}).get(name)
            if points:
                if used >= len(points):
                    return False, None
                return True, points[used].as_tuple()
        if used > 0:
            return False, None
        ready = any(canonical_item(item) == food for item in obs.ready_items)
        return ready, None

    def _orders_by_urgency(self, obs: GameObservation, deadlines: dict[str, float]) -> list[tuple[OrderSlot, str]]:
        """(customer, food) pairs, most urgent first, deterministic order."""
        pairs: list[tuple[OrderSlot, str]] = []
        for customer in obs.customers:
            for entry in customer.items:
                if entry.outstanding > 0:
                    pairs.append((customer, entry.food))
        pairs.sort(key=lambda p: (deadlines.get(p[0].id, 1e9), p[0].id, p[1]))
        return pairs

    def _food_available(self, food: str) -> bool:
        if self.unlocked_foods is None:
            return True
        return food in self.unlocked_foods

    def _stock_order(self, obs: GameObservation, state: WorldState) -> tuple[str, ...]:
        """Dishes to consider for background stocking, most-requested first.

        The old list was a constant, so whichever dish sat last in it was only
        ever stocked as a leftover. Two things order this instead:

        1. dishes that a waiting customer still needs, most outstanding first —
           step 4 normally covers those, but it cannot dispatch while every
           matching station is busy, and this is where a queued request would
           otherwise stall;
        2. the menu in the project's canonical order, so a tie is deterministic.

        `state.total_served` breaks ties toward what this round actually eats.
        """
        pending: dict[str, int] = {}
        for customer in obs.customers:
            for entry in customer.items:
                food = canonical_item(entry.food)
                if not self._food_available(food):
                    continue
                need = entry.outstanding - state.delivered_count(customer.id, food)
                if need > 0:
                    pending[food] = pending.get(food, 0) + need
        menu = ("soda", "icecream", "chicken", "fries", "burger", "pizza")
        ordered = sorted(
            menu,
            key=lambda food: (-pending.get(food, 0),
                              -state.total_served.get(food, 0),
                              menu.index(food)),
        )
        return tuple(ordered)

    def _cook_action(self, customer: OrderSlot, food: str, obs: GameObservation,
                     state: WorldState, now: float, reason: str, priority: int,
                     session_remaining: float | None) -> Action | None:
        if not self._food_available(food):
            return None
        recipe = self.recipes.get(food)
        if recipe is None or (self.require_validated and not recipe.validated):
            return None
        if session_remaining is not None and recipe.duration_hint and \
                session_remaining * 0.9 < recipe.duration_hint:
            return None
        if recipe.duration_hint and self._would_be_stale(customer, now, recipe.duration_hint):
            return None
        if self._already_cooking(food, state, now):
            return None
        station = self._pick_station(obs, state, now, recipe)
        if station is None:
            return None
        key = f"START_COOKING:{station.id}:{food}"
        if state.is_blocked(key, now):
            return None
        params: dict[str, Any] = ({"job_eta": station.job_eta}
                                  if getattr(station, "job_eta", None) is not None else {})
        # A topping the game has declared unavailable must not be tapped: the
        # detector cannot see an empty dispenser, so the tap is pure noise (16 of
        # them in the 2026-11-23 round). The station's own sequence is resolved
        # here so the filtered list can be pinned into `params`, which the
        # executor prefers over the station's raw sequence.
        raw_seq = list(getattr(station, "tap_sequence", None) or [])
        if raw_seq:
            kept, dropped = strip_shortage_taps(raw_seq, obs.shortages)
            if dropped:
                params["tap_sequence"] = [p.as_tuple() if hasattr(p, "as_tuple") else p
                                          for p in kept]
                params["skipped_shortage_taps"] = sorted(set(dropped))
        return Action("START_COOKING", target_id=f"station:{station.id}", item=food,
                      station=station.id, customer=customer.id, reason=reason,
                      priority=priority, confidence=min(customer.confidence, station.confidence),
                      params=params)

    def _would_be_stale(self, customer: OrderSlot, now: float, duration: float) -> bool:
        """Do not start cooking for a customer who is about to leave.

        The meter is a fraction with no seconds mapping, so this never converts
        it into a time budget: it only refuses the clearly hopeless case where
        almost none of the bar is left.
        """
        fill = customer.deadline_fill
        if fill is None or customer.deadline_confidence < 0.5:
            return False
        return fill <= self.deadline_abandon_below

    #: Retention of the old class-level name for callers that reference it.
    COOK_MIN_HOLD_SECONDS = COOK_MIN_HOLD_SECONDS

    @staticmethod
    def _already_cooking(food: str, state: WorldState, now: float | None = None) -> bool:
        return any(
            j.get("item") == food and j.get("alive", True) and not j.get("finished")
            and not (j.get("eta") is not None and now is not None and now >= j["eta"])
            for j in state.station_jobs.values()
        )

    def _pick_station(self, obs: GameObservation, state: WorldState, now: float,
                      recipe: Recipe) -> StationSlot | None:
        """First station that is idle, free of a live job, and named by the recipe."""
        wanted = recipe.stations
        if not wanted:
            # A recipe that never names a station cannot be dispatched: the game
            # would get a tap on a machine that may not make this dish at all.
            return None
        usable: list[StationSlot] = []
        for station in obs.stations:
            if station.confidence < 0.7:
                continue
            if station.state not in USABLE_STATION_STATES:
                continue
            if not self._station_compatible(station.id, wanted):
                continue
            job = state.station_jobs.get(station.id)
            # Oven jobs are tracked per machine, but the detector supplies a
            # tap sequence from the specific shelves it currently sees empty.
            # That visual evidence is stronger than the machine-wide hold: a
            # baking pizza on one shelf must not block loading another empty
            # shelf. Other stations keep the measured anti-thrash hold.
            has_empty_oven_shelf = station.id == "oven" and bool(station.tap_sequence)
            if job and not job.get("finished") and not has_empty_oven_shelf:
                eta = job.get("eta")
                if eta is None or now < eta:
                    continue
                # The ETA has passed, but the detector still sees this station as
                # occupied/empty-but-loaded. The measured ETA (0.25 s for the
                # oven) is a lower bound on cooking time, not a completion
                # signal, so a job whose ETA expired while the station is still
                # visibly busy must not free the slot: that is what re-packed an
                # already-full oven and cost 8 pizza bursts in one round.
                # Only "the station looks idle again" releases it, before the
                # hold expires.
                if now < eta + COOK_MIN_HOLD_SECONDS:
                    continue
            if not self._capacity_allows(station.id, obs, state):
                continue
            usable.append(station)
        if not usable:
            return None
        return sorted(usable, key=lambda s: (s.id, -s.confidence))[0]

    @staticmethod
    def _station_compatible(station_id: str, wanted: set[str]) -> bool:
        return station_id in wanted or station_family(station_id) in wanted

    def _capacity_allows(self, station_id: str, obs: GameObservation, state: WorldState) -> bool:
        """Respect a verified slot count: never run more jobs than slots exist."""
        limit = self._capacity_for(station_id)
        if limit is None:
            return True
        family = station_family(station_id)
        busy = sum(1 for s in state.busy_stations() if station_family(s) == family)
        return busy < limit


class Scheduler:
    """Stateful wrapper: planner + dedupe + failure memory."""

    def __init__(self, planner: Planner, clock=None, action_cooldown: float = 0.25):
        from .timing import Clock

        self.planner = planner
        self.clock = clock or Clock()
        self.state = WorldState()
        self.action_cooldown = action_cooldown
        self.failures: dict[str, int] = {}
        self.history: list[tuple[float, Action]] = []

    def apply_constraints(self, constraints: Any | None) -> None:
        self.planner.apply_constraints(constraints)

    def decide(self, obs: GameObservation, deadline_hint: dict[str, float] | None = None,
               session_remaining: float | None = None) -> Action:
        now = self.clock.now()
        action = self.planner.plan(obs, self.state, now=now,
                                   deadline_hint=deadline_hint,
                                   session_remaining=session_remaining)
        # A shortage banner is new evidence: release every backoff so the game can
        # be re-probed instead of sitting out the whole window.
        if self.state.shortages and action.type == "WAIT" and self.state.blocked_until:
            self.state.blocked_until.clear()
            self.state.blocked_reason.clear()
        # Repeated failure on the same target must not be retried forever.
        if self.failures.get(action.key(), 0) >= 2:
            self.state.block(f"START_COOKING:{action.station}:{action.item}" if action.station
                             else action.key(), now, self.planner.retry_backoff_seconds,
                             f"failed {self.failures[action.key()]}x")
            self.failures.pop(action.key(), None)
            action = Action("REOBSERVE", reason="dedupe", priority=6,
                            params={"failed": action.key()})
        self.history.append((now, action))
        if len(self.history) > 400:
            self.history = self.history[-200:]
        return action

    def note_result(self, action: Action, ok: bool, now: float | None = None,
                    served: list[tuple[str, str | None]] | None = None) -> None:
        now = now or self.clock.now()
        if ok:
            self.failures.pop(action.key(), None)
            if action.type == "START_COOKING":
                entries = (action.params or {}).get("station_items") or (
                    [(action.station, action.item, (action.params or {}).get("job_eta"))]
                    if action.station and action.item else []
                )
                for sid, food, j_eta in entries:
                    eta = (now + float(j_eta)) if j_eta is not None else None
                    self.state.mark_job(sid, food, now, eta=eta)
                    self.state.opening_attempts[sid] = (
                        self.state.opening_attempts.get(sid, 0) + 1
                    )
            if action.type == "COLLECT_READY_ITEM":
                sids = (action.params or {}).get("stations") or (
                    [action.station] if action.station else []
                )
                for sid in sids:
                    self.state.clear_job(sid)
            if action.type == "SERVE_CUSTOMER":
                # A batch only books the customers the card evidence confirmed;
                # the rest stay outstanding and are retried on the next tick.
                pairs = served if served is not None else (
                    [(action.customer, action.item)] if action.customer else []
                )
                for customer, item in pairs:
                    if customer:
                        self.state.note_delivered(customer, item, now)
        else:
            self.failures[action.key()] = self.failures.get(action.key(), 0) + 1

    def pending_jobs(self) -> dict[str, dict[str, Any]]:
        return dict(self.state.station_jobs)
