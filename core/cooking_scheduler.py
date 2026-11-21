"""Deterministic cooking scheduler: the primary decision maker.

It works on the `GameObservation` produced by the vision pipeline and emits
`Action` objects. Two layers:

    Planner   – pure function: observation + world state -> Action | None
    Scheduler – adds per-station/per-customer bookkeeping, cooldowns, and
                double-tap / double-serve protection on top of the planner.

Priorities (strict order, matching the spec):
    1. never let food burn / never start something we cannot finish
    2. serve ready food before the customer leaves
    3. rescue orders close to their deadline
    4. use idle stations
    5. optionally anticipate (only when safe)
    6. never repeat an action that did not work
"""

from __future__ import annotations

import time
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
    """Rolling belief about what we started and what we expect to finish."""

    def __init__(self):
        self.station_jobs: dict[str, dict[str, Any]] = {}
        self.served: dict[str, float] = {}
        self.last_action: tuple[str, float] | None = None
        self.last_sig: tuple[str, float] | None = None

    def mark_job(self, station: str, item: str, now: float, eta: float | None = None) -> None:
        self.station_jobs[station] = {"item": item, "started": now, "eta": eta}

    def note_served(self, customer: str, now: float) -> None:
        self.served[customer] = now

    def recently_served(self, customer: str, now: float, window: float) -> bool:
        ts = self.served.get(customer)
        return ts is not None and (now - ts) < window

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
        self.stale_customer_seconds = float(cfg.get("stale_customer_seconds", 6.0))
        self.serve_dedupe_window = float(cfg.get("serve_dedupe_window_seconds", 4.0))

    # ------------------------------------------------------------------ main
    def plan(self, obs: GameObservation, state: WorldState, now: float | None = None,
             deadline_hint: dict[str, float] | None = None,
             session_remaining: float | None = None) -> Action:
        now = now or time.monotonic()
        deadlines = deadline_hint or {}

        # 1. Stop food burning: anything fully cooked or flagged ready gets collected first.
        for station in obs.stations:
            if station.state == "ready" and station.confidence >= 0.7:
                return Action("COLLECT_READY_ITEM", target_id=f"station:{station.id}",
                              station=station.id, item=station.product,
                              reason="burn_prevention", priority=1)

        # 2. Serve a customer whose food is ready.
        ready_items = list(obs.ready_items)
        best_serve = self._pick_serve(obs, ready_items, state, now)
        if best_serve is not None:
            return best_serve

        # 3. Deadline rescue: start cooking for the most urgent order if a station is free.
        urgent = self._urgent_order(obs, deadlines)
        if urgent is not None:
            station = self._idle_station(obs, state, now, step_hint=urgent)
            if station is not None and self._can_cook(urgent, station, session_remaining):
                return self._start_action(urgent, station, reason="deadline_rescue", priority=3)

        # 4. Use idle stations for any known order we have not started yet.
        pending = [c for c in obs.customers
                   if c.item and c.order_confidence >= 0.0 and not c.served
                   and not state.recently_served(c.id, now, self.serve_dedupe_window)
                   and not self._has_job_for(c.item, obs, state)]
        if pending:
            idle = self._idle_station(obs, state, now)
            if idle is not None:
                n_parallel = len([j for j in state.station_jobs.values() if j.get("alive", True)])
                if n_parallel < self.max_parallel_orders:
                    target = sorted(pending, key=lambda c: deadlines.get(c.id, 1e9))[0]
                    if self._can_cook(target, idle, session_remaining):
                        return self._start_action(target, idle, reason="idle_station", priority=4)

        # 5. Anticipation is a no-op by default: without evidence of the next order
        #    it is never "safe", so we only report it as available.
        if session_remaining is not None and session_remaining < 2.0:
            return Action("WAIT", reason="dedupe", priority=6)

        return Action("WAIT", reason="dedupe", priority=6)

    # --------------------------------------------------------------- helpers
    def _pick_serve(self, obs: GameObservation, ready_items: list[str],
                    state: WorldState, now: float) -> Action | None:
        for customer in obs.customers:
            if not customer.item:
                continue
            if state.recently_served(customer.id, now, self.serve_dedupe_window):
                continue
            recipe = self.recipes.get(customer.item)
            if recipe is None:
                continue
            if customer.item in ready_items or any(r.startswith(customer.item) for r in ready_items):
                return Action("SERVE_CUSTOMER", target_id=customer.id, customer=customer.id,
                              item=customer.item, reason="serve_ready", priority=2,
                              confidence=customer.confidence)
        return None

    def _urgent_order(self, obs: GameObservation, deadlines: dict[str, float]) -> OrderSlot | None:
        candidates = [c for c in obs.customers if c.item and deadlines.get(c.id, 1e9) <= self.deadline_margin * 6]
        if not candidates:
            return None
        return sorted(candidates, key=lambda c: deadlines[c.id])[0]

    def _idle_station(self, obs: GameObservation, state: WorldState, now: float,
                      step_hint: OrderSlot | None = None) -> StationSlot | None:
        for station in obs.stations:
            if station.state not in {"idle"}:
                continue
            job = state.station_jobs.get(station.id)
            if job and not job.get("finished"):
                eta = job.get("eta")
                if eta is None or now < eta:
                    continue
            return station
        return None

    def _has_job_for(self, item: str | None, obs: GameObservation, state: WorldState) -> bool:
        if not item:
            return False
        return any(job.get("item") == item for job in state.station_jobs.values())

    def _can_cook(self, customer: OrderSlot, station: StationSlot, session_remaining: float | None) -> bool:
        recipe = self.recipes.get(customer.item)
        if recipe is None:
            return False
        if self.require_validated and not recipe.validated:
            return False
        if session_remaining is not None and recipe.duration_hint and \
                session_remaining * 0.9 < recipe.duration_hint:
            return False
        return True

    def _start_action(self, customer: OrderSlot, station: StationSlot,
                      reason: str, priority: int) -> Action:
        return Action("START_COOKING", target_id=f"station:{station.id}",
                      item=customer.item, station=station.id, customer=customer.id,
                      reason=reason, priority=priority, confidence=min(customer.confidence, station.confidence))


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

    def decide(self, obs: GameObservation, deadline_hint: dict[str, float] | None = None,
               session_remaining: float | None = None) -> Action:
        now = self.clock.now()
        action = self.planner.plan(obs, self.state, now=now,
                                   deadline_hint=deadline_hint,
                                   session_remaining=session_remaining)
        # anti double-act: if the same action was issued in the previous tick
        # and has already failed twice, force a reobserve.
        if self.failures.get(action.key(), 0) >= 2:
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
            if action.type == "SERVE_CUSTOMER" and action.customer:
                self.state.note_served(action.customer, now)
        else:
            self.failures[action.key()] = self.failures.get(action.key(), 0) + 1

    def pending_jobs(self) -> dict[str, dict[str, Any]]:
        return dict(self.state.station_jobs)
