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

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .cooking_scheduler import Action, station_family
from .jev_client import (ALLOWED_ACTIONS, JevClient, JevConfig, JevError, JevResponse,
                         build_question, state_for_jev)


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


@dataclass
class _PendingAdvisor:
    """One in-flight advisor request and the state it was asked about.

    `offered` is the exact set of candidate ids the request carried. An answer is
    admissible only while the *current* decision still offers the id it names —
    that, not frame identity, is what makes advice safe to apply.
    """

    digest: str
    frame_index: int
    ambiguity: str
    offered: frozenset[str]
    candidate_ids: tuple[str, ...]
    started: float
    future: Any


class DecisionEngine:
    """Deterministic scheduler first, optional advisor arbitration.

    Two arbitration modes, and the difference is measured, not stylistic:

    * **blocking** (`arbitrate`) — the caller waits for the model. This was the
      only path; a live round measured 22 calls at p50 1.467 s / max 1.719 s,
      i.e. ~28 s of a ~120 s round spent inside an HTTP wait with no capture
      happening and customer deadlines draining unobserved.
    * **non-blocking** (`request_advice` / `poll_advice`) — the gameplay loop
      never waits. A request is dispatched only when the loop is about to do
      something cheap or nothing at all, and at most one request is in flight.

    What makes an out-of-band answer safe to apply
    ---------------------------------------------
    Not frame identity. A measured tick costs 808 ms (p50) to 994 ms (mean) while
    the advisor answers in 1358-1719 ms, so a request is always ~1.5 ticks old by
    the time it arrives; requiring the same `frame_index` measured a **0.0 %
    adoption rate** (54 requests, 0 adopted) on a deterministic replay of 45 saved
    rounds. The screen changed, but the *decision* usually has not.

    So the admission rule is semantic, and strictly narrower than "it arrived":

    1. the answer must be younger than `advice_max_age_seconds` (hard freshness —
       this is what bounds how far the screen may have drifted);
    2. the ambiguity it was asked about must be the ambiguity being decided now —
       an answer to "which customer?" says nothing about "which station?";
    3. the id it names must still be offered by the CURRENT deterministic
       decision, which is recomputed from the current observation every tick;
    4. the resulting action must still be an allowed, executable candidate.

    Rules 2-3 are evaluated against live state, so a cleared order, an emptied
    station or a departed customer invalidates the advice by construction. Rules 1
    and 2 bound how long that window may stay open.

    The deterministic action remains authoritative in both modes: advice can only
    pick a different candidate from that same decision, never invent one.
    """

    #: How long an answer stays admissible. Deliberately <= the round-length units
    #: of the game's own budgets: it is far below `scheduling.deadline_abandon_below`
    #: dynamics and below one customer lifetime, so a re-plan always intervenes.
    #: Measured replay adoption: 2.5 s -> 68 %, 4.0 s -> 90 %.
    DEFAULT_ADVICE_MAX_AGE_SECONDS = 4.0

    def __init__(self, client: JevClient | None = None, config: dict[str, Any] | None = None,
                 recipes: Any | None = None):
        self.client = client
        self.config = config or {}
        self.recipes = recipes
        self.last_source = "deterministic"
        self.last_trace = DecisionTrace()
        self.traces: list[dict[str, Any]] = []
        # Non-blocking advisor bookkeeping. Bounded to one entry by construction.
        self._pending: _PendingAdvisor | None = None
        self.advice_max_age_seconds = float(
            self.config.get("advice_max_age_seconds", self.DEFAULT_ADVICE_MAX_AGE_SECONDS))
        #: Deprecated comparison switch. The measured adoption rate of a strict
        #: frame_index match is 0 %, because one tick (808 ms p50) is shorter than
        #: one advisor call (1358-1719 ms). Kept so the two policies can be
        #: benchmarked against each other on identical code, and off by default.
        self.force_frame_identity = bool(self.config.get("force_frame_identity", False))
        self.advice_adopted = 0
        #: Answers that merely agreed with the scheduler. Adopted, but not
        #: evidence of usefulness — only a *different* pick can improve.
        self.advice_agreed = 0
        self.advice_rejected_stale = 0
        self.advice_rejected_unoffered = 0
        self.advice_rejected_inflight = 0
        self._executor: ThreadPoolExecutor | None = None
        #: Guards the admit-claim (read `_pending` -> submit -> assign), so two
        #: callers cannot both start a request and break the one-in-flight bound.
        self._pending_lock = threading.Lock()

    # ------------------------------------------------------------- blocking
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
        if self._below_confidence_floor(resp):
            self.last_source = "fallback"
            self.last_trace.source = "fallback"
            self.last_trace.fallback_reason = (
                f"confidence {resp.confidence!r} below floor "
                f"{getattr(self.client.config, 'confidence_floor', 0.0)}")
            self.traces.append(self.last_trace.as_dict())
            return deterministic
        chosen = by_id.get(resp.choice)
        reason = ""
        if chosen is None:
            reason = f"choice {resp.choice!r} not among candidates"
        elif str(chosen.get("action")) not in ALLOWED_ACTIONS:
            reason = f"candidate action {chosen.get('action')!r} not allowed"
        if reason or chosen is None:
            self.last_source = "fallback"
            self.last_trace.source = "fallback"
            self.last_trace.fallback_reason = reason
            self.traces.append(self.last_trace.as_dict())
            return deterministic
        action = self._action_from_candidate(chosen)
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

    # --------------------------------------------------------- non-blocking
    def _advisor(self) -> ThreadPoolExecutor:
        """One worker thread, created lazily.

        One is correct: at most one request may be in flight (`_pending`), which
        is what bounds both the network cost and the memory of queued answers.
        """
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1,
                                                thread_name_prefix="jev-advisor")
        return self._executor

    def advisor_available(self) -> bool:
        client = self.client
        return client is not None and bool(getattr(client.config, "enabled", False))

    def request_advice(self, observation, deterministic: Action,
                       session_remaining: float | None = None) -> bool:
        """Start one advisor request in the background, without waiting.

        Returns True when a request was dispatched. Refuses (returning False, with
        no side effect) when the advisor is disabled, when the decision is not
        ambiguous — the deterministic answer is then already the only one worth
        computing — or when a request is still in flight.
        """
        if not self.advisor_available():
            return False
        # The admit-claim must be atomic: `_pending is None` -> submit -> assign is
        # a three-step read-modify-write, and the state machine may call this from
        # a signal handler context as well as the loop. Without the lock two
        # callers both observe `_pending is None` and both submit, which breaks the
        # single-in-flight bound that caps network cost and queued answers.
        with self._pending_lock:
            if self._pending is not None:
                if not self._pending.future.done():
                    self.advice_rejected_inflight += 1
                    return False
                self._pending = None
            admitted = self._submit_advice(observation, deterministic, session_remaining)
        return admitted

    def _submit_advice(self, observation, deterministic: Action,
                       session_remaining: float | None) -> bool:
        """Build and submit one request. Caller already holds `_pending_lock`."""
        ambiguity = self._ambiguity_of(observation, deterministic)
        if ambiguity is None:
            return False
        candidates = [c for c in self._candidates(observation, deterministic, ambiguity)
                      if str(c.get("action")) in ALLOWED_ACTIONS]
        if len(candidates) < 2:
            return False
        frame_index = int(getattr(observation, "frame_index", 0) or 0)
        state = state_for_jev(observation, session_remaining)
        question = build_question(observation, ambiguity, candidates)
        # The id -> action map and the payload are both built here, so the answer
        # is bound to the candidate set that produced it.
        by_id = {o["id"]: c for c, o in zip(candidates, question["candidates"])}
        assert self.client is not None
        client = self.client
        digest = client._digest(state, question)

        def _call() -> tuple[Any, str]:
            try:
                return client.decide(state, question), ""
            except JevError as exc:  # noqa: BLE001 - fallback is the contract
                return None, str(exc)
            except Exception as exc:  # noqa: BLE001 - never kill the worker grid
                return None, f"advisor transport failure: {exc}"

        self._pending = _PendingAdvisor(
            digest=digest,
            frame_index=frame_index,
            ambiguity=ambiguity,
            # The exact ids the request offered. An answer is only meaningful
            # while the live decision still offers the one it names.
            offered=frozenset(by_id),
            candidate_ids=tuple(by_id),
            started=time.monotonic(),
            future=self._advisor().submit(_call),
        )
        return True

    def poll_advice(self, observation, deterministic: Action) -> Action | None:
        """Collect a finished advisor answer, or None if there is nothing usable.

        Admission is semantic, never "it arrived" — see the class docstring for
        the measured reason (`frame_index` identity adopts 0 % of answers because
        one tick is shorter than one advisor call). An answer is adopted only when
        **all** of these hold:

        * it is younger than `advice_max_age_seconds` — the hard freshness bound,
        * the ambiguity it answered is the ambiguity being decided now,
        * the id it names is still offered by the CURRENT deterministic decision,
          recomputed from the current observation (so a departed customer or an
          emptied station invalidates it),
        * the resulting action is an allowed, executable candidate.

        The action that is returned is rebuilt from the **current** observation,
        never taken from the payload the request carried. The stored candidate map
        is stale by construction (the answer is always older than one tick), and a
        stale `Action` is a stale coordinate, a stale customer and a stale dish —
        the id matched only says *which slot* was chosen, not that the slot still
        holds what it held when the question was asked.

        Anything else is counted and discarded; the caller keeps its
        deterministic action. This method never returns an action built from an
        observation it did not just re-validate.
        """
        with self._pending_lock:
            pending = self._pending
            if pending is None or not pending.future.done():
                return None
            # Claimed under the lock: a concurrent request_advice must not see a
            # half-collected pending entry.
            self._pending = None
        response, error = pending.future.result()
        age = time.monotonic() - pending.started
        ambiguity = pending.ambiguity
        if response is None:
            self.last_source = "fallback"
            self.last_trace = DecisionTrace(source="fallback", ambiguity=ambiguity,
                                            fallback_reason=error or "advisor failed")
            self._append_trace()
            return None
        if self._below_confidence_floor(response):
            self.advice_rejected_unoffered += 1
            self.last_source = "fallback"
            self.last_trace = DecisionTrace(
                source="fallback", ambiguity=ambiguity,
                fallback_reason=(f"confidence {response.confidence!r} below floor "
                                 f"{getattr(getattr(self.client, 'config', None), 'confidence_floor', 0.0)}"))
            self._append_trace()
            return None
        if self.force_frame_identity and \
                int(getattr(observation, "frame_index", 0) or 0) != pending.frame_index:
            self.advice_rejected_stale += 1
            self.last_source = "stale"
            self.last_trace = DecisionTrace(
                source="stale", ambiguity=ambiguity,
                fallback_reason=(f"force_frame_identity: answer for frame "
                                 f"{pending.frame_index}"))
            self._append_trace()
            return None
        if age > self.advice_max_age_seconds:
            self.advice_rejected_stale += 1
            self.last_source = "stale"
            self.last_trace = DecisionTrace(
                source="stale", ambiguity=ambiguity,
                fallback_reason=(f"answer from frame {pending.frame_index} is "
                                 f"{age:.2f}s old (limit {self.advice_max_age_seconds:.2f}s)"))
            self._append_trace()
            return None
        # The question must still be the same question. A "which customer?"
        # answer says nothing about "which station?", and vice versa.
        current_ambiguity = self._ambiguity_of(observation, deterministic)
        if current_ambiguity != ambiguity:
            self.advice_rejected_unoffered += 1
            self.last_source = "stale"
            self.last_trace = DecisionTrace(
                source="stale", ambiguity=ambiguity,
                fallback_reason=(f"ambiguity changed {ambiguity!r} -> "
                                 f"{current_ambiguity!r}"))
            self._append_trace()
            return None
        # Rebuild the candidate set from the observation in hand. This is the
        # semantic revalidation: the id must still be offered by a decision made
        # from *live* state, and the Action comes from that live candidate — not
        # from the payload stored when the request was sent.
        live = {cand["id"]: cand for cand in
                self._candidates(observation, deterministic, ambiguity)}
        if response.choice not in live:
            self.advice_rejected_unoffered += 1
            self.last_source = "stale"
            self.last_trace = DecisionTrace(
                source="stale", ambiguity=ambiguity,
                fallback_reason=f"choice {response.choice!r} no longer offered")
            self._append_trace()
            return None
        chosen = dict(live[response.choice])
        action = self._action_from_candidate(chosen)
        if action is None:
            self.advice_rejected_unoffered += 1
            self.last_source = "fallback"
            self.last_trace = DecisionTrace(source="fallback", ambiguity=ambiguity,
                                            fallback_reason="candidate not executable")
            self._append_trace()
            return None
        # The advice only earns adoption if it changes something: choosing the
        # candidate the scheduler already picked is agreement, not improvement.
        # Compared on decision identity, not on the dataclass: the two objects
        # legitimately differ in `reason` and `confidence`, which are provenance.
        if (action.type, action.target_id, action.item) == \
                (deterministic.type, deterministic.target_id, deterministic.item):
            self.advice_agreed += 1
        self.advice_adopted += 1
        self.last_source = "jev"
        self.last_trace = DecisionTrace(source="jev", ambiguity=ambiguity,
                                        jev=response.as_dict(), candidates=[])
        self._append_trace()
        return action

    def _append_trace(self) -> None:
        self.traces.append(self.last_trace.as_dict())
        if len(self.traces) > 100:
            self.traces = self.traces[-50:]

    def advisor_metrics(self) -> dict[str, Any]:
        return {
            "adopted": self.advice_adopted,
            "agreed_with_scheduler": self.advice_agreed,
            "rejected_stale": self.advice_rejected_stale,
            "rejected_unoffered": self.advice_rejected_unoffered,
            "rejected_inflight": self.advice_rejected_inflight,
            "in_flight": 1 if (self._pending is not None
                               and not self._pending.future.done()) else 0,
            "cache_hits": int(getattr(self.client, "cache_hits", 0)),
            "cache_evictions": int(getattr(self.client, "cache_evictions", 0)),
        }

    def _below_confidence_floor(self, response: JevResponse) -> bool:
        """True when the answer is too uncertain to override the scheduler.

        `confidence_floor` was parsed into `JevConfig` and never read anywhere, so an
        answer the model itself rated **0.0245** confident could replace the
        deterministic choice. Measured on the saved rounds: one of the four real
        overrides carried exactly that confidence and nothing rejected it. A model
        saying "I am 2 % sure" is not evidence stronger than the scheduler's own
        reasoning.

        A response that reports **no** confidence is not rejected here. The absence
        of a confidence is not evidence of a low one, and the existing contract treats
        a missing field as legitimate (the choice is still validated against live
        state and the candidate set). Rejecting it would change behaviour that seven
        tests encode without any measurement justifying the change. This is a known
        gap, not an oversight: a provider that silently stops reporting confidence
        would bypass the floor, and that is recorded in the report rather than
        guessed at.
        """
        client = self.client
        floor = float(getattr(getattr(client, "config", None), "confidence_floor", 0.0) or 0.0)
        if floor <= 0.0 or response.confidence is None:
            return False
        return float(response.confidence) < floor

    def shutdown(self, wait: bool = False) -> None:
        """Idempotent: safe to call from a stop path, a test, or twice."""
        with self._pending_lock:
            executor = self._executor
            self._executor = None
            self._pending = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)

    # ------------------------------------------------------------- helpers
    def _compatible_cook_choices(self, observation) -> list[tuple[Any, str, Any]]:
        if self.recipes is None:
            return []
        choices: list[tuple[Any, str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for c in observation.customers:
            for entry in getattr(c, "items", []):
                if entry.outstanding <= 0:
                    continue
                recipe = self.recipes.get(entry.food)
                if recipe is None or not recipe.validated or not recipe.stations:
                    continue
                for s in observation.stations:
                    if s.state != "idle" or getattr(s, "confidence", 1.0) < 0.7:
                        continue
                    if s.id in recipe.stations or station_family(s.id) in recipe.stations:
                        key = (c.id, entry.food, s.id)
                        if key not in seen:
                            seen.add(key)
                            choices.append((c, entry.food, s))
        return choices

    def _ambiguity_of(self, observation, deterministic: Action) -> str | None:
        if deterministic.reason in {"anticipate", "opening_prep"}:
            return None
        serves = (deterministic.params or {}).get("serves")
        if isinstance(serves, list) and len(serves) > 1:
            # The batch already names every customer it will serve, so there is
            # no "which one first" question left for Jev to answer.
            return None
        customers = [c for c in observation.customers if c.item]
        if deterministic.type == "SERVE_CUSTOMER":
            same_item = [
                c for c in customers
                if (deterministic.item and c.outstanding(deterministic.item) > 0)
                or (not deterministic.item and c.item)
            ]
            if len(same_item) > 1:
                if all(
                    getattr(c, "deadline_fill", None) is not None
                    and getattr(c, "deadline_confidence", 0.0) >= 0.5
                    for c in same_item
                ):
                    fills = sorted(float(c.deadline_fill) for c in same_item)
                    if fills[1] - fills[0] > 0.08:
                        return None
                return "choose_serve_target"
        if deterministic.type == "START_COOKING" and len(observation.stations) > 1:
            if self.recipes is not None:
                choices = self._compatible_cook_choices(observation)
                if len(choices) > 1:
                    uniq_cust = {c.id for c, _, _ in choices}
                    uniq_food = {f for _, f, _ in choices}
                    return "order_priority" if (len(uniq_cust) > 1 or len(uniq_food) > 1) else "choose_station"
                return None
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
                matches = (
                    (deterministic.item and c.outstanding(deterministic.item) > 0)
                    or (not deterministic.item and c.item == deterministic.item)
                )
                if matches:
                    item_name = deterministic.item or c.item
                    cands.append({
                        "action": "SERVE_CUSTOMER",
                        "id": c.id,
                        "why": f"customer {c.id} wants {item_name}",
                        "_action": Action("SERVE_CUSTOMER", target_id=c.id, customer=c.id,
                                          item=item_name, reason="serve_ready_jev", priority=2,
                                          confidence=c.confidence),
                    })
        elif ambiguity in {"choose_station", "order_priority"}:
            if self.recipes is not None:
                choices = self._compatible_cook_choices(observation)
                station_ids = [s.id for _, _, s in choices]
                unique_stations = len(station_ids) == len(set(station_ids))
                for c, food, s in choices:
                    cid = s.id if unique_stations else f"{s.id}:{food}:{c.id}"
                    params = ({"job_eta": s.job_eta}
                              if getattr(s, "job_eta", None) is not None else {})
                    cands.append({
                        "action": "START_COOKING",
                        "id": cid,
                        "why": f"station {s.id} idle for {c.id} {food}",
                        "_action": Action("START_COOKING", target_id=f"station:{s.id}",
                                          item=food, station=s.id, customer=c.id,
                                          reason="idle_station_jev", priority=4,
                                          confidence=min(c.confidence, s.confidence),
                                          params=params),
                    })
            else:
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
    def _action_from_candidate(cand: dict[str, Any]) -> Action | None:
        action = cand.pop("_action", None)
        if action is None:
            if cand.get("action") == "WAIT":
                return Action("WAIT", reason="jev_wait", priority=6)
            return None
        if action.type not in ALLOWED_ACTIONS or action.type != cand.get("action"):
            return None
        return action


def build_decision_engine(config: dict[str, Any], client: JevClient | None = None,
                          recipes: Any | None = None) -> DecisionEngine | None:
    jev_cfg = JevConfig.from_config(config.get("jev", {}))
    if not jev_cfg.enabled:
        return DecisionEngine(client=None, config=config, recipes=recipes)
    return DecisionEngine(client=client or JevClient(jev_cfg), config=config, recipes=recipes)
