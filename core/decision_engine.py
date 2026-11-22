"""Decision engine: deterministic scheduler first, optional Jev arbitration.

The scheduler is always the source of truth. Jev is consulted only when:
    * it is enabled and the current decision is genuinely ambiguous, and
    * the state digest changed since the last request (cache), and
    * the rate/spacing budget allows.

If anything goes wrong (network, timeout, illegal action, low-confidence
answer) we silently keep the deterministic action and mark the source as
`fallback`, so the bot never stops because the API is down.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .cooking_scheduler import Action
from .jev_client import ALLOWED_ACTIONS, AMBIGUOUS, JevClient, JevConfig, JevError, build_question, state_for_jev


@dataclass
class DecisionTrace:
    source: str = "deterministic"
    ambiguity: str = ""
    jev: dict[str, Any] | None = None
    fallback_reason: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "ambiguity": self.ambiguity,
            "jev": self.jev,
            "fallback_reason": self.fallback_reason,
            "candidates": self.candidates,
        }


class DecisionEngine:
    def __init__(self, client: JevClient | None = None, config: dict[str, Any] | None = None):
        self.client = client
        self.config = config or {}
        self.last_source = "deterministic"
        self.last_trace = DecisionTrace()
        self.traces: list[dict[str, Any]] = []

    # -------------------------------------------------------------- public
    def arbitrate(self, observation, deterministic: Action,
                  session_remaining: float | None = None) -> Action:
        self.last_source = "deterministic"
        self.last_trace = DecisionTrace()
        if self.client is None or not self.client.config.enabled:
            return deterministic
        ambiguity = self._ambiguity_of(observation, deterministic)
        if ambiguity is None:
            return deterministic
        candidates = [c for c in self._candidates(observation, deterministic, ambiguity)
                      if str(c.get("action")) in ALLOWED_ACTIONS]
        if len(candidates) < 2:
            return deterministic
        state = state_for_jev(observation, session_remaining)
        question = build_question(observation, ambiguity, candidates)
        # build_question keeps input order and only assigns unique ids, so the
        # answer id maps back to exactly one candidate.
        by_id = {o["id"]: c for c, o in zip(candidates, question["candidates"])}
        self.last_trace = DecisionTrace(source="jev_attempt", ambiguity=ambiguity, candidates=candidates)
        try:
            resp = self.client.decide(state, question)
        except JevError as exc:
            self.last_source = "fallback"
            self.last_trace.source = "fallback"
            self.last_trace.fallback_reason = str(exc)
            self.traces.append(self.last_trace.as_dict())
            return deterministic
        chosen = by_id.get(resp.choice)
        reason = ""
        if chosen is None:
            reason = f"choice {resp.choice!r} not among candidates"
        elif str(chosen.get("action")) not in ALLOWED_ACTIONS:
            reason = f"candidate action {chosen.get('action')!r} not allowed"
        if reason:
            self.last_source = "fallback"
            self.last_trace.source = "fallback"
            self.last_trace.fallback_reason = reason
            self.traces.append(self.last_trace.as_dict())
            return deterministic
        action = self._action_from_candidate(chosen, deterministic)
        if action is None:
            self.last_source = "fallback"
            self.last_trace.source = "fallback"
            self.last_trace.fallback_reason = "candidate not executable"
            self.traces.append(self.last_trace.as_dict())
            return deterministic
        self.last_source = "jev"
        self.last_trace.source = "jev"
        self.last_trace.jev = resp.as_dict()
        self.traces.append(self.last_trace.as_dict())
        if len(self.traces) > 100:
            self.traces = self.traces[-50:]
        return action

    # ------------------------------------------------------------- helpers
    def _ambiguity_of(self, observation, deterministic: Action) -> str | None:
        customers = [c for c in observation.customers if c.item]
        if deterministic.type == "SERVE_CUSTOMER":
            same_item = [c for c in customers if c.item == deterministic.item]
            if len(same_item) > 1:
                return "choose_serve_target"
        if deterministic.type == "START_COOKING" and len(observation.stations) > 1:
            idle = [s for s in observation.stations if s.state == "idle"]
            if len(idle) > 1:
                return "order_priority" if len(customers) > 1 else "choose_station"
        if deterministic.type == "REOBSERVE":
            return "recover"
        return None

    def _candidates(self, observation, deterministic: Action, ambiguity: str) -> list[dict[str, Any]]:
        cands: list[dict[str, Any]] = []
        if ambiguity == "choose_serve_target":
            for c in observation.customers:
                if c.item == deterministic.item:
                    cands.append({
                        "action": "SERVE_CUSTOMER",
                        "id": c.id,
                        "why": f"customer {c.id} wants {c.item}",
                        "_action": Action("SERVE_CUSTOMER", target_id=c.id, customer=c.id,
                                          item=c.item, reason="serve_ready_jev", priority=2,
                                          confidence=c.confidence),
                    })
        elif ambiguity in {"choose_station", "order_priority"}:
            for s in observation.stations:
                if s.state != "idle":
                    continue
                cands.append({
                    "action": "START_COOKING",
                    "id": s.id,
                    "why": f"station {s.id} idle for {deterministic.item}",
                    "_action": Action("START_COOKING", target_id=f"station:{s.id}",
                                      item=deterministic.item, station=s.id,
                                      customer=deterministic.customer,
                                      reason="idle_station_jev", priority=4),
                })
        elif ambiguity == "recover":
            for s in observation.stations:
                if s.state == "ready":
                    cands.append({
                        "action": "COLLECT_READY_ITEM",
                        "id": s.id,
                        "why": f"{s.id} ready",
                        "_action": Action("COLLECT_READY_ITEM", target_id=f"station:{s.id}",
                                          station=s.id, item=s.product,
                                          reason="burn_prevention_jev", priority=1),
                    })
        cands.append({"action": "WAIT", "id": "wait",
                      "why": "do nothing this tick",
                      "_action": Action("WAIT", reason="jev_wait", priority=6)})
        return cands

    @staticmethod
    def _action_from_candidate(cand: dict[str, Any], fallback: Action) -> Action | None:
        action = cand.pop("_action", None)
        if action is None:
            if cand.get("action") == "WAIT":
                return Action("WAIT", reason="jev_wait", priority=6)
            return None
        if action.type not in ALLOWED_ACTIONS or action.type != cand.get("action"):
            return None
        return action


def build_decision_engine(config: dict[str, Any], client: JevClient | None = None) -> DecisionEngine | None:
    jev_cfg = JevConfig.from_config(config.get("jev", {}))
    if not jev_cfg.enabled:
        return DecisionEngine(client=None, config=config)
    return DecisionEngine(client=client or JevClient(jev_cfg), config=config)
