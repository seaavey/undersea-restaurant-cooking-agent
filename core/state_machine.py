"""State machine that drives capture -> perceive -> decide -> act -> verify.

States
    INIT -> OBSERVE -> DECIDE -> ACT -> VERIFY -> (OBSERVE | RECOVER | DONE)
    PAUSED, STOPPED, RECOVER, ERROR are reachable from most states.

Control surface (also used by main.py): start(), pause(), resume(), stop(),
emergency_stop(). The loop is synchronous and single-threaded so the software
stays predictable on a 2-core laptop; main.py runs it in a thread.
"""

from __future__ import annotations

import time
import traceback
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

from .action_executor import ActionExecutor, GuardError
from .cooking_scheduler import Action, Scheduler
from .latency import LatencyRecorder, RateMeter, StageRates
from .order_detector import GameObservation, OrderDetector
from .timing import Clock


class State(str, Enum):
    INIT = "INIT"
    OBSERVE = "OBSERVE"
    DECIDE = "DECIDE"
    ACT = "ACT"
    VERIFY = "VERIFY"
    RECOVER = "RECOVER"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"
    DONE = "DONE"
    ERROR = "ERROR"


@dataclass
class StepResult:
    state: State
    observation: GameObservation | None
    action: Action | None
    execution: Any | None
    elapsed: float
    note: str = ""


class EmergencyStop(Exception):
    pass


class CookingAgent:
    def __init__(
        self,
        capture,
        detector: OrderDetector,
        scheduler: Scheduler,
        executor: ActionExecutor,
        config: dict[str, Any] | None = None,
        logger: Callable[[str, dict[str, Any]], None] | None = None,
        clock: Clock | None = None,
        preview_writer: Callable[[Any, GameObservation], None] | None = None,
        decision_engine=None,
        entry_gate=None,
        shop_state=None,
        recorder: LatencyRecorder | None = None,
    ):
        cfg = config or {}
        self.capture = capture
        self.detector = detector
        self.scheduler = scheduler
        self.executor = executor
        self.decision_engine = decision_engine
        # Optional read-only shop intelligence (core/shop_state.py). Duck-typed:
        # an unread shop must never block gameplay.
        self.shop_state = shop_state
        self.default_round_seconds = float(cfg.get("round_seconds_default", 0.0)) or None
        self.clock = clock or Clock()
        self.tick = float(cfg.get("tick_seconds", 0.45))
        self.session_seconds = float(cfg.get("session_seconds", 300.0))
        self.max_actions_before_resync = int(cfg.get("max_actions_before_resync", 40))
        self.unknown_recovery_attempts = int(cfg.get("unknown_state_recovery_attempts", 3))
        self.dry_run = bool(cfg.get("dry_run", True))
        #: Consult the advisor out-of-band instead of blocking the tick on it.
        #: Default true: a measured p50 1.47 s blocking call per ambiguous
        #: decision is the largest avoidable stall in the loop.
        self.nonblocking_advisor = bool(cfg.get("nonblocking_advisor", True))
        self.log = logger or (lambda msg, extra: None)
        self.preview_writer = preview_writer
        self.entry_gate = entry_gate
        self.entry_status = "not_required" if entry_gate is None else "pending"

        self.state = State.INIT
        self.observation: GameObservation | None = None
        self.frame = None
        self.actions_taken = 0
        self.steps = 0
        self._paused = False
        self._stop = False
        self._paused_at: float | None = None
        self._resume_offset = 0.0
        self._started_at: float | None = None
        self._actions_since_resync = 0
        self._consecutive_unknown = 0
        self._prefetched_frame: Any | None = None
        self._prefetched_observation: GameObservation | None = None
        self._last_serve_card_gone: bool = False
        self._serve_outcome: str | None = None
        # Per-target verdicts for the last serve action. A batch serve fills one
        # entry per customer; the counters are incremented from these, not from
        # the action, so a three-customer batch is three serves.
        self._serve_results: list[dict[str, Any]] = []
        self._serve_confirmed: list[tuple[str, str | None]] = []
        #: `ready_sources` as the planner saw them, snapshotted before a gesture.
        self._pre_serve_sources: dict[str, list[list[int]]] = {}
        # Customers seen in the previous frame. A card that vanishes without the
        # agent serving it is an abandoned order (the user's "customer kabur"),
        # which no metric counted before.
        self._seen_customers: set[str] = set()
        # Optional measured round clock (core/round_clock.py). When present it is
        # the authority for "how much playable time is left"; the configured round
        # length only supplies the seconds-per-fraction scale and a prior.
        self.round_clock = None
        self._clock_sample = None
        self.abandoned: list[dict[str, Any]] = []
        # Customers this agent just served. Their card disappearing is a
        # delivery, not a walk-out. A set because one batch can serve three.
        self._last_served_customers: set[str] = set()
        # Customers a dispatched gesture was aimed at, whose own verdict was
        # `card_disappeared`: the serve may have landed, or the card expired, and
        # the pixels do not separate those. A departure here is evidence-poor,
        # not a walk-out, so it is counted apart from `abandoned` instead of
        # being booked as a customer who left unserved.
        self._ambiguous_served_customers: set[str] = set()
        self.exits_ambiguous: list[dict[str, Any]] = []
        #: Deadline meter per customer id, as last read: {"fill", "confidence",
        #: "first_seen"}. The pixels cannot say *why* a card vanished, but the
        #: meter says how close to expiring it was when the agent last saw it,
        #: and that is the difference between "slow" and "served".
        self._deadline_trace: dict[str, dict[str, Any]] = {}
        #: Every observed departure with the evidence that can separate a
        #: served customer from one that walked out. Written as one `exit`
        #: record per departure, whether or not the old counters book it.
        self.exits: list[dict[str, Any]] = []
        self.transitions: list[tuple[float, State, State, str]] = []
        # Per-tick latency instrumentation. `recorder` is optional so callers that
        # do not benchmark (every existing test, the navigator) pay nothing.
        self.recorder = recorder
        self.rates = {
            "capture": RateMeter(),
            "vision": RateMeter(),
            "decision": RateMeter(),
            "action": RateMeter(),
        }
        self.metrics = {
            "frames": 0,
            "actions": 0,
            "verified": 0,
            "failed_actions": 0,
            "served": 0,
            "serve_confirmed": 0,
            "serve_probable": 0,
            "serve_failed": 0,
            "serve_expired": 0,
            "serve_unknown": 0,
            "serve_planned": 0,
            "serve_dispatched": 0,
            "serve_verification_checks": 0,
            "serve_verification_retries": 0,
            "abandoned": 0,
            "exits_ambiguous": 0,
            "recoveries": 0,
            "jev_calls": 0,
            "jev_fallbacks": 0,
            "jev_stale": 0,
            "unknown_frames": 0,
            "entry": "pending",
        }

    # ------------------------------------------------------------- controls
    def start(self) -> None:
        self._started_at = self.clock.now()
        self._set(State.OBSERVE, "start")

    def pause(self) -> None:
        if self.state in {State.STOPPED, State.DONE, State.ERROR}:
            return
        self._paused = True
        self._paused_at = self.clock.now()
        self._prefetched_frame = None
        self._prefetched_observation = None
        self._set(State.PAUSED, "user pause")

    def resume(self) -> None:
        if not self._paused:
            return
        if self._paused_at is not None:
            self._resume_offset += self.clock.now() - self._paused_at
            self._paused_at = None
        self._paused = False
        self._set(State.OBSERVE, "user resume")

    def stop(self) -> None:
        self._stop = True
        self._release_advisor()
        self._set(State.STOPPED, "user stop")

    def emergency_stop(self) -> None:
        self._stop = True
        self._release_advisor()
        self._set(State.STOPPED, "EMERGENCY STOP")

    def _release_advisor(self) -> None:
        """Idempotent: a stop path must not depend on the advisor's thread state.

        The advisor thread holds no device handle and sends nothing, so cancelling
        it is always safe; `wait=False` keeps the emergency path immediate.
        """
        shutdown = getattr(self.decision_engine, "shutdown", None)
        if callable(shutdown):
            shutdown(wait=False)

    def _record(self, stage: str, started_ns: int) -> None:
        """Record one pipeline stage from a `perf_counter_ns` start; a no-op otherwise.

        Also ticks the per-stage event meter so the report can separate capture
        fps, vision fps and decision throughput — four numbers that are easy to
        confuse and that "30 fps video" must never be used to stand in for.
        """
        if self.recorder is None:
            return
        self.recorder.span(stage, started_ns)
        meter = self.rates.get(stage)
        if meter is not None:
            meter.tick()

    def _set(self, new: State, why: str = "") -> None:
        if new != self.state:
            self.transitions.append((self.clock.now(), self.state, new, why))
            if len(self.transitions) > 200:
                self.transitions = self.transitions[-100:]
        self.state = new
        self.log("state", {"state": new.value, "why": why})

    # ------------------------------------------------------------ one tick
    def step(self) -> StepResult:
        t0 = self.clock.now()
        if self._stop:
            self._set(State.STOPPED, "loop saw stop flag")
            return StepResult(self.state, self.observation, None, None, 0.0)
        if self._paused:
            return StepResult(State.PAUSED, self.observation, None, None, 0.0)
        if self._started_at is not None and self.session_remaining() is not None and self.session_remaining() <= 0:
            self._set(State.DONE, "session time exhausted")
            return StepResult(self.state, self.observation, None, None, 0.0)

        self.steps += 1
        try:
            self._set(State.OBSERVE, "tick")
            if self._prefetched_frame is not None:
                self.frame = self._prefetched_frame
                self._prefetched_frame = None
                self.metrics["frames"] += 1
                if self.recorder is not None:
                    self.recorder.count("prefetched_frames")
                if self._prefetched_observation is not None:
                    self.observation = self._prefetched_observation
                    self._prefetched_observation = None
                else:
                    t_vision = time.perf_counter_ns()
                    self.observation = self.detector.detect(self.frame)
                    self._record("vision", t_vision)
            else:
                t_capture = time.perf_counter_ns()
                self.frame = self.capture.capture()
                self._record("capture", t_capture)
                if self.recorder is not None:
                    meta = getattr(self.frame, "meta", None) or {}
                    age = meta.get("frame_age")
                    if isinstance(age, (int, float)):
                        self.recorder.add("frame_age", float(age))
                    dropped = meta.get("dropped_frames")
                    if isinstance(dropped, int) and dropped:
                        self.recorder.count("dropped_frames", dropped)
                    self.recorder.count("frames_captured")
                self.metrics["frames"] += 1
                t_vision = time.perf_counter_ns()
                self.observation = self.detector.detect(self.frame)
                self._record("vision", t_vision)
            if hasattr(self.scheduler, "state") and hasattr(self.scheduler.state, "prune_customers"):
                self.scheduler.state.prune_customers({c.id for c in self.observation.customers})
            self._track_customer_exits()
            if self.round_clock is not None:
                # Fold this frame's countdown observation into the clock. The
                # frame is the same one the detector just read, so the reading and
                # the gameplay observation describe the same instant.
                try:
                    from .screen_capture import frame_image

                    self._clock_sample = self.round_clock.observe(
                        frame_image(self.frame), now=self.clock.now())
                except Exception as exc:  # noqa: BLE001 - a clock must never break a tick
                    self.log("round_clock", {"error": str(exc)})
            if self.preview_writer:
                self.preview_writer(self.frame, self.observation)

            if self.entry_gate is not None and self.entry_status == "entry_failed":
                self._set(State.RECOVER, "entry previously failed; gameplay remains blocked")
                return StepResult(self.state, self.observation, None, None,
                                  self.clock.now() - t0, "entry failed; no gameplay action")
            if self.entry_status == "pending":
                gate = self.entry_gate.enter(dry_run=self.dry_run)
                self.log("entry_gate", gate.as_dict())
                if gate.status == "entry_confirmed":
                    self.entry_status = "entry_confirmed"
                    self.observation = self.detector.detect(self.frame)
                    return StepResult(self.state, self.observation, None, None,
                                      self.clock.now() - t0, "entry confirmed")
                if gate.status == "no_entry_visible":
                    if self._has_positive_gameplay_evidence(self.observation):
                        self.entry_status = "already_inside"
                        self.log("entry_gate", {"note": "positive gameplay evidence detected"})
                    else:
                        self.entry_status = "pending"
                        self._set(State.OBSERVE, "entry not visible; gameplay unconfirmed")
                        return StepResult(self.state, self.observation, None, None,
                                          self.clock.now() - t0, "entry not confirmed")
                else:
                    self.entry_status = "entry_failed"
                    self._set(State.RECOVER, f"entry gate {gate.status}")
                    return StepResult(self.state, self.observation, None, None,
                                      self.clock.now() - t0, f"entry gate {gate.status}")
            elif self.entry_status == "already_inside" and not self._has_positive_gameplay_evidence(self.observation):
                self.entry_status = "pending"
                self._set(State.OBSERVE, "gameplay evidence lost; entry unconfirmed")
                return StepResult(self.state, self.observation, None, None,
                                  self.clock.now() - t0, "gameplay no longer confirmed")

            unknown = self._is_unknown(self.observation)
            if unknown:
                self.metrics["unknown_frames"] += 1
                self._consecutive_unknown += 1
                if self._consecutive_unknown >= self.unknown_recovery_attempts:
                    self._set(State.RECOVER, "unknown game state")
                    self.metrics["recoveries"] += 1
                    self._recover()
                    self._consecutive_unknown = 0
                    return StepResult(self.state, self.observation, None, None,
                                      self.clock.now() - t0, "recovered from unknown state")
            else:
                self._consecutive_unknown = 0

            self._set(State.DECIDE, "observed")
            t_decide = time.perf_counter_ns()
            action = self._decide()
            if self._prefetched_observation is not None and self._prefetched_observation is self.observation:
                self._prefetched_observation = None
            self._record("plan", t_decide)
            if action is None:
                self._set(State.OBSERVE, "no action")
                return StepResult(self.state, self.observation, None, None, self.clock.now() - t0)
            if self.recorder is not None:
                # A WAIT is a decision ("do not act this tick"), so it counts as
                # one. Only a real gesture counts as a command — collapsing the
                # two would report a decision rate the executor never matched.
                self.recorder.count("decisions")
                if action.type not in {"WAIT", "REOBSERVE"}:
                    self.recorder.count("commands")

            self._set(State.ACT, action.type)
            # Snapshot what the planner saw BEFORE the gesture, while
            # self.observation is still the pre-serve frame. Reading it after
            # `_confirm_serve` logged the post-serve counter instead, which made
            # every drag look like it came from a point the detector never
            # reported (measured on the 2026-11-24 12:27 round: 12 of 12 pizza
            # drags "not in list" purely because of the capture order).
            self._pre_serve_sources = self._log_ready_sources()
            t_action = time.perf_counter_ns()
            execution = self.executor.execute(action, self.observation.as_dict(), frame=self.frame)
            if action.type not in {"WAIT", "REOBSERVE"}:
                # WAIT/REOBSERVE send no gesture, so timing them as a dispatch
                # would inflate the actionable latency with idle ticks.
                self._record("dispatch", t_action)
            self.actions_taken += 1
            self.metrics["actions"] += 1
            self._actions_since_resync += 1

            self._set(State.VERIFY, action.type)
            ok = bool(getattr(execution, "ok", False))
            self._last_serve_card_gone = False
            self._serve_outcome = None
            self._serve_results = []
            self._serve_confirmed = []
            serve_unchanged = (
                action.type == "SERVE_CUSTOMER"
                and not ok
                and "target region unchanged" in str(getattr(execution, "error", ""))
            )
            if action.type == "SERVE_CUSTOMER" and (ok or serve_unchanged):
                ok, note = self._confirm_serve(action, execution=execution)
                if ok:
                    if hasattr(execution, "ok"):
                        execution.ok = True
                    if hasattr(execution, "error"):
                        execution.error = ""
                else:
                    if hasattr(execution, "ok"):
                        execution.ok = False
                    if hasattr(execution, "error"):
                        execution.error = note
            serve_targets: list[tuple[str, str | None]] = []
            if action.type == "SERVE_CUSTOMER":
                serve_targets = self._serve_targets(action, execution)
                # One counter per dish handed over, not per action: a batch of
                # three is three planned serves and can be three proofs.
                self.metrics["serve_planned"] += len(serve_targets)
                self.metrics["serve_dispatched"] += (
                    len(serve_targets) if getattr(execution, "dispatched", False) else 0
                )
                if not self._serve_results:
                    self.metrics["serve_unknown"] += len(serve_targets)
                for result in self._serve_results:
                    bucket = {
                        "probable_success": "serve_probable",
                        "confirmed_success": "serve_confirmed",
                        "expired": "serve_expired",
                        "confirmed_failure": "serve_failed",
                    }.get(result["outcome"], "serve_unknown")
                    self.metrics[bucket] += 1
                    if result["ok"]:
                        self._serve_confirmed.append((result["customer"], result["item"]))
            ambiguous_serve = (
                action.type == "SERVE_CUSTOMER"
                and bool(self._serve_results)
                and all(result.get("evidence") == "card_disappeared"
                        for result in self._serve_results)
            )
            # A vanished card means the drag may have landed or the order may
            # have expired. Keep it visible in serve metrics, but don't count
            # it as a repeatable execution failure and back off the target.
            self.scheduler.note_result(action, ok or ambiguous_serve, now=self.clock.now(),
                                       served=self._serve_confirmed if action.type == "SERVE_CUSTOMER" else None)
            if ok and action.type == "SERVE_CUSTOMER":
                # Remember who we just served: their card disappearing is a
                # delivery, not an abandoned order.
                self._last_served_customers.update(c for c, _ in self._serve_confirmed)
            if action.type == "SERVE_CUSTOMER" and getattr(execution, "dispatched", False):
                # A dropped dish whose card was already gone at verification is
                # evidence-poor, not proof of failure: the serve may have landed
                # or the order expired. Book that customer as ambiguous so the
                # next tick does not report their departure as a walk-out the
                # agent never attempted to serve.
                self._ambiguous_served_customers.update(
                    result["customer"] for result in self._serve_results
                    if result.get("evidence") == "card_disappeared"
                )
            if ok and action.type == "SERVE_CUSTOMER" and self._last_serve_card_gone and action.customer:
                st = getattr(self.scheduler, "state", None)
                if st is not None:
                    st.clear_customer(action.customer)
            if ok and action.type == "SERVE_CUSTOMER" and self._serve_confirmed:
                self._prefetched_frame = getattr(execution, "after_frame", None)
                self._prefetched_observation = self.observation
            if action.type in {"WAIT", "REOBSERVE"}:
                self._prefetched_frame = None
                self._prefetched_observation = None
            elif action.type != "SERVE_CUSTOMER" and getattr(execution, "after_frame", None) is not None:
                self._prefetched_frame = execution.after_frame
                self._prefetched_observation = None
            if ok:
                self.metrics["verified"] += 1
                if action.type == "SERVE_CUSTOMER":
                    self.metrics["served"] += len(self._serve_confirmed)
            else:
                self.metrics["failed_actions"] += 1
            payload = execution.as_dict() if hasattr(execution, "as_dict") else {"raw": str(execution)}
            if action.type == "SERVE_CUSTOMER" and self._serve_results:
                payload["serve_results"] = self._serve_results
                payload["ready_sources"] = self._pre_serve_sources
            self.log("action", {"result": payload})

            if self._actions_since_resync >= self.max_actions_before_resync:
                self._actions_since_resync = 0
                self.log("resync", {"reason": "action budget reached"})

            self._set(State.OBSERVE, "verified")
            return StepResult(self.state, self.observation, action, execution,
                              self.clock.now() - t0)
        except EmergencyStop:
            self._set(State.STOPPED, "emergency")
            raise
        except StopIteration:
            self._set(State.DONE, "input exhausted")
            return StepResult(self.state, self.observation, None, None, self.clock.now() - t0)
        except GuardError as exc:
            self.log("guard", {"error": str(exc)})
            self._set(State.OBSERVE, f"guard: {exc}")
            return StepResult(self.state, self.observation, None, None, self.clock.now() - t0)
        except Exception as exc:  # noqa: BLE001
            self.log("error", {"error": str(exc), "trace": traceback.format_exc()[-1500:]})
            self._set(State.ERROR, str(exc))
            return StepResult(self.state, self.observation, None, None, self.clock.now() - t0)

    @staticmethod
    def _has_positive_gameplay_evidence(observation: GameObservation | None) -> bool:
        if observation is None:
            return False
        return any(c.confidence >= 0.7 for c in observation.customers) or \
            any(s.confidence >= 0.7 for s in observation.stations)

    # --------------------------------------------------------------- helpers
    def _decide(self) -> Action | None:
        if self.observation is None:
            return None
        self._apply_shop_constraints()
        deadlines = self._deadline_hints()
        action = self.scheduler.decide(self.observation, deadlines, self.round_remaining())
        if self.decision_engine is not None:
            action = self._arbitrate(action)
        if action.type == "WAIT":
            self.log("wait_context", self._wait_context())
        if action.type in {"WAIT", "REOBSERVE"}:
            self.log("decide", {"action": action.as_dict()})
        return action

    def _wait_context(self) -> dict[str, Any]:
        """Capture why a no-op tick may leave visible orders waiting.

        The planner returns WAIT after it finds no ready item to serve and no
        eligible cooking action. Preserve the observed orders and station/job
        state so offline logs can show which input made every candidate
        ineligible instead of reducing the tick to `no_action`.
        """
        obs = self.observation
        world = getattr(self.scheduler, "state", None)
        planner = getattr(self.scheduler, "planner", None)
        now = self.clock.now()
        customers = []
        delivered_count = getattr(world, "delivered_count", None)
        for customer in (obs.customers if obs is not None else []):
            outstanding = []
            for entry in customer.items:
                delivered = (delivered_count(customer.id, entry.food)
                             if callable(delivered_count) else 0)
                remaining = max(0, entry.outstanding - delivered)
                if remaining:
                    outstanding.append({"item": entry.food,
                                        "outstanding": entry.outstanding,
                                        "accounted_delivered": delivered,
                                        "still_needed": remaining})
            if outstanding:
                customers.append({"customer": customer.id,
                                  "items": outstanding,
                                  "deadline_fill": customer.deadline_fill,
                                  "deadline_confidence": round(customer.deadline_confidence, 3),
                                  "order_confidence": round(customer.order_confidence, 3)})
        blocked = {}
        for key, until in (getattr(world, "blocked_until", {}) or {}).items():
            if until > now:
                blocked[key] = {"remaining_seconds": round(until - now, 2),
                                "reason": getattr(world, "blocked_reason", {}).get(key, "")}
        return {
            "frame": obs.frame_index if obs is not None else None,
            "customers_waiting": customers,
            "stations": ([{"id": station.id, "state": station.state,
                           "product": station.product,
                           "confidence": round(station.confidence, 3),
                           "progress": round(station.progress, 3),
                           "tap_sequence_count": len(station.tap_sequence)}
                          for station in obs.stations] if obs is not None else []),
            "ready_items": list(obs.ready_items) if obs is not None else [],
            "ready_source_counts": ({name: len(points) for name, points
                                      in obs.ready_sources.items()}
                                     if obs is not None else {}),
            "shortages": list(obs.shortages) if obs is not None else [],
            "busy_stations": (world.busy_stations(now) if world is not None else []),
            "station_jobs": (world.station_jobs if world is not None else {}),
            "blocked_actions": blocked,
            "scheduler_failures": getattr(self.scheduler, "failures", {}),
            "max_parallel_orders": getattr(planner, "max_parallel_orders", None),
            "round_remaining": self.round_remaining(),
        }

    def _arbitrate(self, action: Action) -> Action:
        """Let the advisor refine the deterministic action without stalling a tick.

        The advisor is consulted in the background; its answer is applied only
        when it still describes this frame (see `DecisionEngine.poll_advice`).
        A missed answer costs nothing — the deterministic action is already the
        authority. Measured blocking cost that this avoids: p50 1.467 s per call
        (22 calls, 1 live round), during which no frame is captured.
        """
        engine = self.decision_engine
        assert engine is not None
        assert self.observation is not None
        if not self.nonblocking_advisor:
            action = engine.arbitrate(self.observation, action,
                                      session_remaining=self.session_remaining())
            source = getattr(engine, "last_source", "")
            if source == "jev":
                self.metrics["jev_calls"] += 1
            elif source == "fallback":
                self.metrics["jev_fallbacks"] += 1
            return action

        advised = engine.poll_advice(self.observation, action)
        if advised is not None:
            self.metrics["jev_calls"] += 1
            self.log("jev", dict(engine.last_trace.as_dict(),
                                 advisor=engine.advisor_metrics()))
            return advised
        source = getattr(engine, "last_source", "")
        if source == "fallback":
            self.metrics["jev_fallbacks"] += 1
            self.metrics["jev_stale"] += 1
            self.log("jev_skipped", dict(engine.last_trace.as_dict()))
        elif source == "stale":
            self.metrics["jev_stale"] += 1
            self.log("jev_skipped", dict(engine.last_trace.as_dict()))
        # Ask for advice for the *next* tick while this one proceeds with the
        # deterministic answer. Only dispatched when nothing is already in flight.
        engine.request_advice(self.observation, action,
                              session_remaining=self.session_remaining())
        return action

    def _log_ready_sources(self) -> dict[str, list[list[int]]]:
        """What the detector believed was on the counter, for one serve action.

        Recorded next to the drags so a round log can answer a question the
        current logs cannot: was a source point dragged a second time because
        the detector still reported it, or because the planner reused a point
        after it was consumed?

        This is instrumentation only — nothing reads it back, and it changes no
        decision. The 2026-11-24 rounds showed one soda source used 7 times and
        still verifying, so a blanket "never reuse a source" guard would be
        wrong; the data has to come first.
        """
        obs = self.observation
        sources = getattr(obs, "ready_sources", None) or {}
        out: dict[str, list[list[int]]] = {}
        for food, points in sources.items():
            pairs = []
            for point in points:
                try:
                    pairs.append(list(point.as_tuple()))
                except AttributeError:
                    pairs.append([int(point[0]), int(point[1])])
            out[str(food)] = pairs
        return out

    def _serve_targets(self, action: Action,
                       execution: Any | None = None) -> list[tuple[str, str | None]]:
        """(customer, item) pairs this action claims to serve, in dispatch order.

        The executor's `attempted` list wins because it records what was really
        dragged (a refused batch attempts nothing). Falling back to the action's
        own parameters keeps stub executors in tests working.
        """
        attempted = getattr(execution, "attempted", None) if execution is not None else None
        if attempted:
            pairs = [(str(entry.get("customer")), entry.get("item"))
                     for entry in attempted
                     if isinstance(entry, dict) and entry.get("customer")]
            if pairs:
                return pairs
        serves = (action.params or {}).get("serves")
        if isinstance(serves, list):
            pairs = [(str(serve.get("customer")), serve.get("item"))
                     for serve in serves
                     if isinstance(serve, dict) and serve.get("customer")]
            if pairs:
                return pairs
        return [(action.customer, action.item)] if action.customer else []

    def _classify_serves(self, targets: list[tuple[str, str | None]], deltas: list) -> list[dict[str, Any]]:
        """One verdict per customer, never one verdict for the whole batch."""
        from .action_verification import ServeOutcome, classify_serve

        results: list[dict[str, Any]] = []
        for customer, item in targets:
            verification = classify_serve(customer, item, deltas)
            results.append({
                "customer": customer,
                "item": item,
                "ok": verification.outcome is ServeOutcome.PROBABLE_SUCCESS,
                "outcome": verification.outcome.value,
                "reason": verification.reason,
                "evidence": verification.evidence,
            })
        return results

    @staticmethod
    def _serve_note(results: list[dict[str, Any]]) -> str:
        """A single reason for the action, without inventing a batch verdict."""
        if len(results) == 1:
            return str(results[0]["reason"])
        done = sum(1 for result in results if result["ok"])
        missed = [f"{r['customer']}: {r['reason']}" for r in results if not r["ok"]]
        if not missed:
            return f"{done}/{len(results)} served"
        return f"{done}/{len(results)} served; " + "; ".join(missed)

    def _log_serve_verify(self, action: Action, results: list[dict[str, Any]],
                          deltas: list, source: str) -> None:
        deltas_view = [(d.customer, d.consumed(), d.card_gone) for d in deltas]
        for result in results:
            self.log("serve_verify", {"customer": result["customer"],
                                      "item": result["item"],
                                      "ok": result["ok"], "reason": result["reason"],
                                      "source": source, "outcome": result["outcome"],
                                      "evidence": result["evidence"],
                                      "batch_size": len(results),
                                      "deltas": deltas_view})
        self._serve_outcome = results[0]["outcome"] if len(results) == 1 else (
            "probable_success" if any(r["ok"] for r in results) else "unknown"
        )

    def _adopt_after(self, after: GameObservation, frame: Any) -> None:
        """Use the verified frame as this tick's observation (no re-capture)."""
        self.observation = after
        self._prefetched_frame = frame
        self._prefetched_observation = after
        self._last_serve_card_gone = False

    def _confirm_serve(self, action: Action, execution: Any | None = None) -> tuple[bool, str]:
        """Re-read the post-action frame without overstating its evidence.

        `serve_outcome` distinguishes item-count changes from ambiguous card
        disappearance. This path has no independent game-score signal, so it
        cannot promote a count decrease to confirmed success or infer expiration.
        A batch is classified per customer: one card's decrease never stands in
        for another card's missing evidence.
        """
        from .action_verification import diff_cards

        before = self.observation
        if before is None:
            return False, "no observation before serve"
        targets = self._serve_targets(action, execution)
        if not targets:
            return False, "no serve target on the action"

        exec_after = getattr(execution, "after_frame", None) if execution is not None else None
        checked_after_frame = False
        if exec_after is not None:
            checked_after_frame = True
            try:
                after = self.detector.detect(exec_after)
            except Exception as exc:  # noqa: BLE001 - unverified is the safe verdict
                return False, f"serve verification failed: {exc}"
            deltas = diff_cards(before.customers, after.customers)
            self.metrics["serve_verification_checks"] += 1
            results = self._classify_serves(targets, deltas)
            self._serve_results = results
            self._log_serve_verify(action, results, deltas, source="after_frame")
            if any(result["ok"] for result in results):
                self._adopt_after(after, exec_after)
                return True, self._serve_note(results)
            if all(result["evidence"] == "card_disappeared" for result in results):
                return False, self._serve_note(results)
            time.sleep(0.20)
        if checked_after_frame:
            self.metrics["serve_verification_checks"] += 1
        try:
            after_frame = self.capture.capture()
            after = self.detector.detect(after_frame)
        except Exception as exc:  # noqa: BLE001 - unverified is the safe verdict
            return False, f"serve verification failed: {exc}"
        deltas = diff_cards(before.customers, after.customers)
        self.metrics["serve_verification_checks"] += 1
        self.metrics["serve_verification_retries"] += int(checked_after_frame)
        results = self._classify_serves(targets, deltas)
        self._serve_results = results
        self._log_serve_verify(action, results, deltas, source="recapture")
        ok = any(result["ok"] for result in results)
        if ok:
            self._adopt_after(after, after_frame)
        return ok, self._serve_note(results)

    def _track_customer_exits(self) -> None:
        """Record every customer departure, with the evidence that separates them.

        A card can vanish for three different reasons and the old counters could
        only see two of them:

        * `delivered` - the agent booked this customer as served.
        * `ambiguous` - the agent dropped food on them and the verifier found the
          card already gone (`card_disappeared`). "Served" and "expired just
          then" are the same pixels.
        * `unserved`  - nobody served them; the card simply went away.

        Counting only the last one as `abandoned` made the metric say 0 walk-outs
        on rounds where 98 customers demonstrably left, because the agent almost
        always drags something before a card expires. The departure is therefore
        always recorded in `self.exits` with the evidence attached, and the legacy
        `abandoned` / `exits_ambiguous` lists are kept for continuity, not as the
        answer to "did anyone leave".

        Two signals are captured per departure, because the pixels alone cannot
        say why:
        * `deadline_fill` - the card's own meter at the last frame it was seen.
          Small means the order was about to expire; this is read, not assumed.
        * `returned` - whether the same slot id showed a card again before the
          round ended. A slot that goes empty and is refilled is a *different*
          person, which is why a departing id is remembered rather than reused.

        Only real gameplay frames are counted. The entry page, the round-end
        overlay and any frame where the gameplay clock is absent show no cards at
        all, and treating that as "everyone left" would invent abandonments.
        """
        obs = self.observation
        if obs is None:
            return
        current = {c.id for c in obs.customers}
        # Remember what the meter said while the card was still visible: once it
        # is gone this is unreadable, and a departure with no fill recorded is
        # reported as `None` rather than a made-up urgency.
        for card in obs.customers:
            fill = getattr(card, "deadline_fill", None)
            conf = getattr(card, "deadline_confidence", 0.0) or 0.0
            self._deadline_trace[card.id] = {
                "fill": None if fill is None else round(float(fill), 4),
                "confidence": round(float(conf), 3),
            }
        gone = self._seen_customers - current
        if gone and not self._gameplay_visible():
            # Screen changed class (entry page, summary overlay, loading); the
            # baseline must reset instead of counting a mass departure. The
            # served-customer exemption goes with it: this reset already means we
            # cannot tell who left, so it must not survive to exempt a reused id
            # on the next gameplay frame either.
            self._seen_customers = current
            self._last_served_customers.clear()
            self._ambiguous_served_customers.clear()
            return
        for cid in sorted(gone):
            trace = self._deadline_trace.get(cid) or {}
            fill = trace.get("fill")
            # Every departure gets one record with its evidence, so "how many
            # customers left, and could the agent even have reached them" is
            # answerable from the log instead of inferred from a counter whose
            # definition changed.
            record = {
                "customer": cid,
                "t": round(self.clock.now(), 3),
                "frame": self.metrics["frames"],
                "deadline_fill": fill,
                "deadline_confidence": trace.get("confidence"),
                "served": cid in self._last_served_customers,
                "attempted": cid in self._ambiguous_served_customers,
            }
            self._deadline_trace.pop(cid, None)
            if cid in self._last_served_customers:
                # The served customer's departure has now been observed, so the
                # exemption is spent. Keeping it would also exempt the *next*
                # customer that reuses this slot id.
                self._last_served_customers.discard(cid)
                self._ambiguous_served_customers.discard(cid)
                record["kind"] = "delivered"
                self.exits.append(record)
                self.log("customer_exit", record)
                continue
            if cid in self._ambiguous_served_customers:
                # We did serve this customer; only the proof was ambiguous. Their
                # exit is spent evidence, not an unserved walk-out.
                self._ambiguous_served_customers.discard(cid)
                self.exits_ambiguous.append({
                    "customer": cid,
                    "t": round(self.clock.now(), 3),
                    "frame": self.metrics["frames"],
                })
                self.metrics["exits_ambiguous"] += 1
                record["kind"] = "ambiguous"
                self.exits.append(record)
                self.log("customer_exit", record)
                self.log("customer_exit_ambiguous", {"customer": cid,
                                                     "frame": self.metrics["frames"]})
                continue
            self.abandoned.append({
                "customer": cid,
                "t": round(self.clock.now(), 3),
                "frame": self.metrics["frames"],
            })
            self.metrics["abandoned"] += 1
            record["kind"] = "unserved"
            self.exits.append(record)
            self.log("customer_exit", record)
            self.log("customer_abandoned", {"customer": cid,
                                            "frame": self.metrics["frames"]})
        self._seen_customers = current
        # A mark explains exactly ONE departure observation: the card the
        # verifier found already gone. One still marked here means the card was
        # visible again in this frame, so the drag did not serve them — a later
        # departure is a real walk-out and must not inherit the exemption. This
        # is the same false-exemption bug as keeping a served id forever, and it
        # was measured: on the 12:40 round the marked slot was seen present again
        # before its departure 17 of 33 times.
        self._ambiguous_served_customers.clear()

    def _gameplay_visible(self) -> bool:
        """True when the current frame is gameplay rather than a menu/overlay."""
        obs = self.observation
        if obs is None:
            return False
        return bool(obs.customers) or bool(getattr(obs, "stations", None)) \
            or self.entry_status in {"entry_confirmed", "not_required"}

    def _apply_shop_constraints(self) -> None:
        """Feed verified shop state into the planner, dropping stale readings.

        Called every tick because a shop visit can change capacity, round length
        or unlocked food mid-session; the scheduler must not keep using the old
        numbers.
        """
        if self.shop_state is None:
            return
        try:
            from .shop_state import cook_constraints

            constraints = cook_constraints(self.shop_state)
        except Exception as exc:  # noqa: BLE001 - shop state must never break play
            self.log("shop", {"error": str(exc)})
            return
        if constraints is None:
            return
        self.scheduler.apply_constraints(constraints)
        if getattr(self.scheduler.planner, "capacity_mismatch", None):
            self.log("shop", {"capacity_mismatch":
                              self.scheduler.planner.capacity_mismatch})

    def _deadline_hints(self) -> dict[str, float]:
        """Urgency score per customer: SMALLER = more urgent.

        Source of truth is the deadline meter on the order card (measured on
        real frames: it drains monotonically). Customers whose meter could not
        be read keep the maximum score so they never preempt a measured one;
        they are not given a made-up deadline.
        """
        if self.observation is None:
            return {}
        now = self.clock.now()
        hints: dict[str, float] = {}
        for c in self.observation.customers:
            fill = getattr(c, "deadline_fill", None)
            conf = getattr(c, "deadline_confidence", 0.0)
            if fill is not None and conf >= 0.5:
                hints[c.id] = float(fill) * 1000.0   # 0.95 -> 950, 0.10 -> 100
            else:
                hints[c.id] = 1e9 - (now - (getattr(c, "first_seen", 0.0) or now))
        return hints

    def _is_unknown(self, obs: GameObservation | None) -> bool:
        if obs is None:
            return True
        has_customers = len(obs.customers) > 0
        has_stations = len(obs.stations) > 0
        return not has_customers and not has_stations

    def _recover(self) -> None:
        self.log("recover", {"attempt": self.metrics["recoveries"]})
        self._prefetched_frame = None
        self._prefetched_observation = None
        self.detector.tracker.reset()
        time.sleep(min(0.5 * self.metrics["recoveries"], 2.0))

    def session_remaining(self) -> float | None:
        """Local automation watchdog: how long *we* may keep tapping.

        This is not the in-game round length (`round_remaining` is). Keeping them
        separate stops a 300 s watchdog from being mistaken for a 60-120 s round.
        """
        if self._started_at is None or self.session_seconds <= 0:
            return None
        elapsed = self.clock.now() - self._started_at - self._resume_offset
        if self._paused_at is not None:
            elapsed -= self.clock.now() - self._paused_at
        return max(0.0, self.session_seconds - elapsed)

    def round_remaining(self) -> float | None:
        """In-game round clock, from verified shop state or an explicit config.

        Returns None when the round length is unknown, which makes the scheduler
        skip the "can this dish finish in time" check instead of inventing one.

        A configured default is a *guess*, not a reading. Once such a guess has
        been spent it degrades to `None` instead of `0.0`: the scheduler treats
        0.0 as measured truth and stops starting jobs for the rest of the round,
        which is what abandoned five stations in the 2026-11-23 live round while
        the game still had ~30 s of countdown left. A verified reading
        (`shop_state.round_seconds`) keeps hard-stopping at 0.0, because there
        the round really is over.

        When a `RoundClock` is attached it wins: measured bar fractions remain
        estimates in seconds unless a countdown source is validated. Only a
        confirmed result overlay may report a terminal zero.
        """
        if self.round_clock is not None:
            # A measured clock is strictly better evidence than any prior, so it
            # short-circuits the estimate chain below. `None` here means the clock
            # is genuinely unknown (unreadable bar, spent prior) and the scheduler
            # must skip its time tests rather than refuse every dish.
            return self.round_clock.remaining_seconds()
        seconds = None
        measured = False
        if self.shop_state is not None:
            field = getattr(self.shop_state, "round_seconds", None)
            if field is not None and getattr(field, "usable", lambda *_: False)():
                seconds = float(field.value)
                measured = True
        if seconds is None:
            seconds = self.default_round_seconds
        if seconds is None:
            return None
        # The countdown is a property of the round, not of our watchdog.
        elapsed = self.session_remaining()
        if elapsed is None:
            return seconds
        spent = max(0.0, self.session_seconds - elapsed)
        remaining = max(0.0, seconds - spent)
        if remaining <= 0.0 and not measured:
            # The guess says the round should be over; the game disagrees (we are
            # still observing gameplay). Report "unknown" so the scheduler falls
            # back to its no-clock behaviour instead of refusing every job.
            return None
        return remaining

    # ------------------------------------------------------------------ loop
    def run(self, max_steps: int | None = None, realtime: bool = True) -> list[StepResult]:
        self.start()
        results: list[StepResult] = []
        while self.state not in {State.STOPPED, State.DONE, State.ERROR}:
            if max_steps is not None and len(results) >= max_steps:
                break
            t0 = time.monotonic()
            results.append(self.step())
            if self.state in {State.STOPPED, State.DONE, State.ERROR}:
                break
            if realtime and not self._paused:
                spent = time.monotonic() - t0
                if self.tick > spent:
                    time.sleep(self.tick - spent)
        return results

    def _exit_summary(self) -> dict[str, Any]:
        """Departures grouped so "who left" cannot be answered with one number.

        `abandoned` alone is not the head count: it drops every departure the
        agent had already touched, which was almost all of them. This reports the
        three kinds separately plus how many of the ambiguous ones were already
        close to expiring when the agent last saw the card, which is the only
        measured evidence that separates "too slow" from "served".
        """
        by_kind: dict[str, int] = {"delivered": 0, "ambiguous": 0, "unserved": 0}
        fills: list[float] = []
        for exit_ in self.exits:
            by_kind[exit_.get("kind", "unserved")] = \
                by_kind.get(exit_.get("kind", "unserved"), 0) + 1
            if exit_.get("kind") == "ambiguous" and exit_.get("deadline_fill") is not None:
                fills.append(float(exit_["deadline_fill"]))
        fills.sort()
        return {
            "total": len(self.exits),
            "by_kind": by_kind,
            "ambiguous_with_measured_fill": len(fills),
            "ambiguous_fill_median": (round(fills[len(fills) // 2], 3) if fills else None),
            "ambiguous_fill_min": (round(fills[0], 3) if fills else None),
            # 0.05 is `scheduling.deadline_abandon_below`: a card below it is one
            # the scheduler itself treats as effectively gone.
            "ambiguous_near_expiry": sum(1 for f in fills if f <= 0.05),
            "note": ("`total` is every observed departure. `unserved` is the old "
                     "`abandoned`; `ambiguous` means the agent dragged food at that "
                     "customer and the card was already gone, which is neither a "
                     "proven delivery nor a proven walk-out"),
        }

    def summary(self) -> dict[str, Any]:
        self.metrics["entry"] = self.entry_status
        metrics = dict(self.metrics)
        classified = sum(metrics[key] for key in (
            "serve_confirmed", "serve_probable", "serve_failed", "serve_expired",
            "serve_unknown",
        ))
        metrics["serve_unknown"] += max(0, metrics["serve_planned"] - classified)
        out = {
            "state": self.state.value,
            "steps": self.steps,
            "metrics": metrics,
            "pending_jobs": self.scheduler.pending_jobs(),
            "failures": dict(self.scheduler.failures),
            "abandoned": list(self.abandoned),
            "exits_ambiguous": list(self.exits_ambiguous),
            "exits": list(self.exits),
            "exit_summary": self._exit_summary(),
            "transitions": [(round(t, 2), a.value, b.value, why) for t, a, b, why in self.transitions[-12:]],
        }
        if self.recorder is not None:
            rates = StageRates(
                capture_fps=self.rates["capture"].rate(),
                vision_fps=self.rates["vision"].rate(),
                decision_fps=self.rates["decision"].rate(),
                action_fps=self.rates["action"].rate(),
            )
            out["latency"] = self.recorder.report()
            out["rates"] = rates.as_dict()
        return out
