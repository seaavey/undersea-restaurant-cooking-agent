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

from .order_detector import GameObservation, OrderSlot, StationSlot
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
    "idle_station": 4,
    "anticipate": 5,
    "dedupe": 6,
}

# Only these states may receive a new cooking action.
USABLE_STATION_STATES = {"idle"}


def station_family(station_id: str) -> str:
    """`oven_2` -> `oven`: slot ids share their machine family by prefix."""
    return str(station_id).split("_", 1)[0]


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
        self.served: dict[str, float] = {}
        self.delivered: dict[str, dict[str, int]] = {}
        self.blocked_until: dict[str, float] = {}
        self.blocked_reason: dict[str, str] = {}
        self.shortages: list[str] = []

    # ---------------------------------------------------------------- jobs
    def mark_job(self, station: str, item: str, now: float, eta: float | None = None) -> None:
        self.station_jobs[station] = {"item": item, "started": now, "eta": eta, "finished": False}

    def clear_job(self, station: str) -> None:
        self.station_jobs.pop(station, None)

    def job_for(self, station: str) -> dict[str, Any] | None:
        return self.station_jobs.get(station)

    def busy_stations(self) -> list[str]:
        return [s for s, j in self.station_jobs.items() if j.get("alive", True) and not j.get("finished")]

    # ------------------------------------------------------------ delivery
    def note_delivered(self, customer: str, item: str | None, now: float) -> None:
        if not item:
            return
        counts = self.delivered.setdefault(customer, {})
        counts[item] = counts.get(item, 0) + 1
        self.served.setdefault(customer, now)

    def delivered_count(self, customer: str, item: str) -> int:
        return self.delivered.get(customer, {}).get(item, 0)

    def recently_served(self, customer: str, now: float, window: float) -> bool:
        ts = self.served.get(customer)
        return ts is not None and (now - ts) < window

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
    def __init__(self, recipes: RecipeBook, config: dict[str, Any] | None = None,
                 require_validated: bool = True):
        cfg = config or {}
        self.recipes = recipes
        self.require_validated = require_validated
        self.deadline_margin = float(cfg.get("min_deadline_margin_seconds", 1.2))
        self.max_parallel_orders = int(cfg.get("max_parallel_orders", 4))
        self.serve_dedupe_window = float(cfg.get("serve_dedupe_window_seconds", 4.0))
        self.retry_backoff_seconds = float(cfg.get("retry_backoff_seconds", 12.0))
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
        for station in obs.stations:
            if station.state == "ready" and station.confidence >= 0.7:
                key = f"COLLECT_READY_ITEM:{station.id}"
                if state.is_blocked(key, now):
                    continue
                return Action("COLLECT_READY_ITEM", target_id=f"station:{station.id}",
                              station=station.id, item=station.product,
                              reason="burn_prevention", priority=1)

        # 2. Serve a customer whose food is ready.
        best_serve = self._pick_serve(obs, state, now, deadlines)
        if best_serve is not None:
            return best_serve

        # 3. Deadline rescue: start cooking for the most urgent order if a station is free.
        for customer, food in self._orders_by_urgency(obs, deadlines):
            action = self._cook_action(customer, food, obs, state, now,
                                       reason="deadline_rescue", priority=3,
                                       session_remaining=session_remaining)
            if action is not None:
                return action

        # 4. Use idle stations for any outstanding order.
        if len(state.busy_stations()) < self.max_parallel_orders:
            for customer, food in self._orders_by_urgency(obs, deadlines):
                action = self._cook_action(customer, food, obs, state, now,
                                           reason="idle_station", priority=4,
                                           session_remaining=session_remaining)
                if action is not None:
                    return action

        # 5. Anticipation is a no-op by default: without evidence of the next order
        #    it is never "safe", so we only report it as available.
        return Action("WAIT", reason="dedupe", priority=6)

    # --------------------------------------------------------------- helpers
    def _pick_serve(self, obs: GameObservation, state: WorldState, now: float,
                    deadlines: dict[str, float] | None = None) -> Action | None:
        """Serve the most urgent customer whose dish is already ready."""
        deadlines = deadlines or {}
        for customer in sorted(obs.customers, key=lambda c: (deadlines.get(c.id, 1e9), c.id)):
            if not customer.items:
                continue
            if state.recently_served(customer.id, now, self.serve_dedupe_window):
                continue
            for entry in customer.items:
                outstanding = entry.outstanding
                already = state.delivered_count(customer.id, entry.food)
                if outstanding <= already:
                    continue
                if not self._food_available(entry.food):
                    continue
                if entry.food in obs.ready_items or any(r.startswith(entry.food) for r in obs.ready_items):
                    key = f"SERVE_CUSTOMER:{customer.id}:{entry.food}"
                    if state.is_blocked(key, now):
                        continue
                    return Action("SERVE_CUSTOMER", target_id=customer.id, customer=customer.id,
                                  item=entry.food, reason="serve_ready", priority=2,
                                  confidence=customer.confidence)
        return None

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
        if self._already_cooking(food, state):
            return None
        station = self._pick_station(obs, state, now, recipe)
        if station is None:
            return None
        key = f"START_COOKING:{station.id}:{food}"
        if state.is_blocked(key, now):
            return None
        return Action("START_COOKING", target_id=f"station:{station.id}", item=food,
                      station=station.id, customer=customer.id, reason=reason,
                      priority=priority, confidence=min(customer.confidence, station.confidence))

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

    @staticmethod
    def _already_cooking(food: str, state: WorldState) -> bool:
        return any(j.get("item") == food and j.get("alive", True) and not j.get("finished")
                   for j in state.station_jobs.values())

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
            if job and not job.get("finished"):
                eta = job.get("eta")
                if eta is None or now < eta:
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

    def note_result(self, action: Action, ok: bool, now: float | None = None) -> None:
        now = now or self.clock.now()
        if ok:
            self.failures.pop(action.key(), None)
            if action.type == "START_COOKING" and action.station and action.item:
                self.state.mark_job(action.station, action.item, now)
            if action.type == "COLLECT_READY_ITEM" and action.station:
                self.state.clear_job(action.station)
            if action.type == "SERVE_CUSTOMER" and action.customer:
                self.state.note_delivered(action.customer, action.item, now)
        else:
            self.failures[action.key()] = self.failures.get(action.key(), 0) + 1

    def pending_jobs(self) -> dict[str, dict[str, Any]]:
        return dict(self.state.station_jobs)
