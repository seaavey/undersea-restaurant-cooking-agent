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
        self._last_served_customer: str | None = None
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
            "recoveries": 0,
            "jev_calls": 0,
            "jev_fallbacks": 0,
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
        self._set(State.STOPPED, "user stop")

    def emergency_stop(self) -> None:
        self._stop = True
        self._set(State.STOPPED, "EMERGENCY STOP")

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
                    self.entry_status = (
                        "awaiting_gameplay" if getattr(self.entry_gate, "pending_action", None)
                        else "entry_confirmed"
                    )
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
            elif self.entry_status == "awaiting_gameplay":
                if not self._has_positive_gameplay_evidence(self.observation):
                    self._set(State.OBSERVE, "waiting for positive gameplay evidence")
                    return StepResult(self.state, self.observation, None, None, self.clock.now() - t0)
                self.entry_gate.confirm_gameplay()
                self.entry_status = "entry_confirmed"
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

            if action.type == "SERVE_CUSTOMER":
                self.metrics["serve_planned"] += 1
            self._set(State.ACT, action.type)
            t_action = time.perf_counter_ns()
            execution = self.executor.execute(action, self.observation.as_dict(), frame=self.frame)
            if getattr(execution, "dispatched", False):
                self._record("dispatch", t_action)
            self.actions_taken += 1
            self.metrics["actions"] += 1
            self._actions_since_resync += 1

            self._set(State.VERIFY, action.type)
            ok = bool(getattr(execution, "ok", False))
            self._last_serve_card_gone = False
            self._serve_outcome = None
            serve_unchanged = (
                action.type == "SERVE_CUSTOMER"
                and not ok
                and "target region unchanged" in str(getattr(execution, "error", ""))
            )
            serve_observable = (
                (getattr(execution, "dispatched", False)
                 or getattr(execution, "visual_ok", None) is not None)
                and getattr(execution, "after_frame", None) is not None
            )
            note = getattr(execution, "error", "")
            if action.type == "SERVE_CUSTOMER" and (serve_observable or ok or serve_unchanged):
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
            if action.type == "SERVE_CUSTOMER":
                outcome = self._serve_outcome or "unknown"
                action_id = getattr(execution, "action_id", None)
                journal = getattr(self.executor, "journal", None)
                dispatched = bool(getattr(execution, "dispatched", False))
                self.metrics["serve_dispatched"] += int(dispatched)
                if action_id:
                    execution.semantic_outcome = outcome
                    if journal is not None and dispatched:
                        journal.note_semantic(action_id, action.type, outcome, note)
                if self._serve_outcome == "probable_success":
                    self.metrics["serve_probable"] += 1
                elif self._serve_outcome == "confirmed_success":
                    self.metrics["serve_confirmed"] += 1
                elif self._serve_outcome == "expired":
                    self.metrics["serve_expired"] += 1
                elif self._serve_outcome == "confirmed_failure":
                    self.metrics["serve_failed"] += 1
                else:
                    self.metrics["serve_unknown"] += 1
            self.scheduler.note_result(action, ok, now=self.clock.now())
            if ok and action.type == "SERVE_CUSTOMER" and action.customer:
                # Remember who we just served: their card disappearing is a
                # delivery, not an abandoned order.
                self._last_served_customer = action.customer
            if ok and action.type == "SERVE_CUSTOMER" and self._last_serve_card_gone and action.customer:
                st = getattr(self.scheduler, "state", None)
                if st is not None:
                    st.served.pop(action.customer, None)
                    st.delivered.pop(action.customer, None)
            if ok and action.type == "SERVE_CUSTOMER" and self._serve_outcome == "probable_success":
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
                    self.metrics["served"] += 1
            else:
                self.metrics["failed_actions"] += 1
            self.log("action", {"result": execution.as_dict() if hasattr(execution, "as_dict") else str(execution)})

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
            action = self.decision_engine.arbitrate(self.observation, action,
                                                    session_remaining=self.session_remaining())
            if getattr(self.decision_engine, "last_source", "") == "jev":
                self.metrics["jev_calls"] += 1
            elif getattr(self.decision_engine, "last_source", "") == "fallback":
                self.metrics["jev_fallbacks"] += 1
        if action.type in {"WAIT", "REOBSERVE"}:
            self.log("decide", {"action": action.as_dict()})
        return action

    def _confirm_serve(self, action: Action, execution: Any | None = None) -> tuple[bool, str]:
        """Re-read the post-action frame without overstating its evidence.

        `serve_outcome` distinguishes item-count changes from ambiguous card
        disappearance. This path has no independent game-score signal, so it
        cannot promote a count decrease to confirmed success or infer expiration.
        """
        from .action_verification import (
            ServeOutcome, classify_serve, diff_cards,
        )

        before = self.observation
        if before is None:
            return False, "no observation before serve"

        exec_after = getattr(execution, "after_frame", None) if execution is not None else None
        sources = ("after_frame", "recapture") if exec_after is not None else ("recapture",)
        for index, source in enumerate(sources):
            retry = index > 0
            self.metrics["serve_verification_retries"] += int(retry)
            self.metrics["serve_verification_checks"] += 1
            event = {"customer": action.customer, "item": action.item, "source": source,
                     "action_id": getattr(execution, "action_id", None), "retry": retry}
            try:
                after_frame = exec_after if source == "after_frame" else self.capture.capture()
                after = self.detector.detect(after_frame)
            except Exception as exc:  # noqa: BLE001 - unverified is the safe verdict
                reason = f"serve verification failed: {exc}"
                self._serve_outcome = ServeOutcome.UNKNOWN.value
                self.log("serve_verify", {**event, "ok": False, "reason": reason,
                                          "outcome": self._serve_outcome, "evidence": "observation_error"})
                return False, reason
            deltas = diff_cards(before.customers, after.customers)
            verification = classify_serve(action.customer or "", action.item, deltas)
            ok, reason = verification.outcome is ServeOutcome.PROBABLE_SUCCESS, verification.reason
            self._serve_outcome = verification.outcome.value
            self.log("serve_verify", {**event, "ok": ok, "reason": reason,
                                      "outcome": self._serve_outcome,
                                      "evidence": verification.evidence,
                                      "deltas": [(d.customer, d.consumed(), d.card_gone) for d in deltas]})
            if ok:
                self.observation = after
                self._prefetched_frame = after_frame
                self._prefetched_observation = after
                return True, reason
            if verification.evidence == "card_disappeared":
                return False, reason
            if index + 1 < len(sources):
                time.sleep(0.20)
        return False, reason

    def _track_customer_exits(self) -> None:
        """Count customers whose card vanished without this agent serving them.

        A served customer's card also disappears, so exit alone is not evidence
        of abandonment: the id must not be the one we just served. Both cases
        remove the card, which is why the served id is cleared here before the
        comparison.

        Only real gameplay frames are counted. The entry page, the round-end
        overlay and any frame where the gameplay clock is absent show no cards at
        all, and treating that as "everyone left" would invent abandonments.
        """
        obs = self.observation
        if obs is None:
            return
        current = {c.id for c in obs.customers}
        gone = self._seen_customers - current
        if gone and not self._gameplay_visible():
            # Screen changed class (entry page, summary overlay, loading); the
            # baseline must reset instead of counting a mass departure. The
            # served-customer exemption goes with it: this reset already means we
            # cannot tell who left, so it must not survive to exempt a reused id
            # on the next gameplay frame either.
            self._seen_customers = current
            self._last_served_customer = None
            return
        served_now = self._last_served_customer
        for cid in sorted(gone):
            if cid == served_now:
                # The served customer's departure has now been observed, so the
                # exemption is spent. Keeping it would also exempt the *next*
                # customer that reuses this slot id.
                self._last_served_customer = None
                continue
            self.abandoned.append({
                "customer": cid,
                "t": round(self.clock.now(), 3),
                "frame": self.metrics["frames"],
            })
            self.metrics["abandoned"] += 1
            self.log("customer_abandoned", {"customer": cid,
                                            "frame": self.metrics["frames"]})
        self._seen_customers = current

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
