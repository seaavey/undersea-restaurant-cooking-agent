"""Multi-round session orchestrator with strict ticket & recipe safety gates.

Coordinates:
    navigate (to Undersea entry) -> read real HUD ticket balance
    -> safety gates (dry_run / ticket > 0 / validated_recipes > 0)
    -> tap Mulai -> run gameplay round -> confirm Tagihan -> repeat.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .game_navigator import GAMEPLAY_CONFIRMED, UNDERSEA_RESTAURANT


@dataclass
class OrchestratorResult:
    status: str
    rounds_played: int = 0
    tickets_start: int | None = None
    tickets_end: int | None = None
    validated_recipes: int = 0
    jev_enabled: bool = False
    jev_provider: str = ""
    detail: str = ""
    rounds: list[dict[str, Any]] = field(default_factory=list)
    nav_last: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "rounds_played": self.rounds_played,
            "tickets_start": self.tickets_start,
            "tickets_end": self.tickets_end,
            "validated_recipes": self.validated_recipes,
            "jev_enabled": self.jev_enabled,
            "jev_provider": self.jev_provider,
            "detail": self.detail,
            "rounds": list(self.rounds),
            "nav_last": self.nav_last,
        }


def _as_log_fn(logger):
    if logger is None:
        return lambda *a, **k: None
    if callable(logger):
        return logger

    def _log(msg: str, payload=None):
        try:
            logger.info("%s %s", msg, payload if payload is not None else "")
        except Exception:  # noqa: BLE001
            pass

    return _log


class SessionOrchestrator:
    """Fail-closed multi-round loop on top of GameNavigator + TicketGuard."""

    HARD_ROUND_CAP = 100

    def __init__(
        self,
        navigator,
        ticket_reader: Callable[[], Any],
        round_runner: Callable[[], dict[str, Any]],
        validated_recipe_count: int = 0,
        dry_run: bool = True,
        max_rounds: int = 1,
        until_empty: bool = False,
        allow_unvalidated_rounds: bool = False,
        allow_ticket_spend: bool = False,
        jev_enabled: bool = False,
        jev_provider: str = "",
        logger=None,
    ):
        self.navigator = navigator
        self.ticket_reader = ticket_reader
        self.round_runner = round_runner
        self.validated_recipe_count = int(validated_recipe_count)
        self.dry_run = bool(dry_run)
        self.max_rounds = max(1, int(max_rounds))
        self.until_empty = bool(until_empty)
        self.allow_unvalidated_rounds = bool(allow_unvalidated_rounds)
        self.allow_ticket_spend = bool(allow_ticket_spend)
        self.jev_enabled = bool(jev_enabled)
        self.jev_provider = str(jev_provider)
        self.log = _as_log_fn(logger)
        self._stop = False

    def emergency_stop(self) -> None:
        self._stop = True
        if hasattr(self.navigator, "emergency_stop"):
            self.navigator.emergency_stop()

    def _read_tickets_safe(self):
        try:
            return self.ticket_reader()
        except Exception as exc:  # noqa: BLE001
            self.log("orchestrator", {"ticket_read_error": str(exc)})
            return None

    def _run_nav(self, allow_ticket_spend: bool):
        self.navigator.allow_ticket_spend = bool(allow_ticket_spend)
        try:
            return self.navigator.run()
        finally:
            self.navigator.allow_ticket_spend = False

    def run(self) -> OrchestratorResult:
        result = OrchestratorResult(
            status="failed",
            validated_recipes=self.validated_recipe_count,
            jev_enabled=self.jev_enabled,
            jev_provider=self.jev_provider,
        )

        while (not self._stop
               and (self.until_empty or result.rounds_played < self.max_rounds)
               and result.rounds_played < self.HARD_ROUND_CAP):
            nav_res = self._run_nav(allow_ticket_spend=False)
            result.nav_last = nav_res.as_dict()

            if self._stop or nav_res.status == "stopped":
                result.status = "stopped"
                result.detail = "emergency stop during navigation"
                return result

            if self.dry_run:
                if nav_res.status in {"dry_run", "entry_ready"}:
                    if nav_res.final_state == UNDERSEA_RESTAURANT:
                        reading = self._read_tickets_safe()
                        if reading is not None and reading.known and reading.count is not None:
                            result.tickets_start = reading.count
                            result.tickets_end = reading.count
                    result.status = "dry_run"
                    result.detail = nav_res.detail
                    return result
                result.status = nav_res.status
                result.detail = nav_res.detail
                return result

            # Already inside gameplay when play started
            if nav_res.status == "reached" and nav_res.final_state == GAMEPLAY_CONFIRMED:
                if self.validated_recipe_count == 0 and not self.allow_unvalidated_rounds:
                    result.status = "blocked_no_validated_recipes"
                    result.detail = ("already inside gameplay, but 0 validated recipes; "
                                     "refusing automated cooking")
                    return result
                round_summary = self.round_runner()
                result.rounds_played += 1
                result.rounds.append({
                    "round": result.rounds_played,
                    "tickets_before": None,
                    "entry": nav_res.as_dict(),
                    "summary": round_summary,
                })
                continue

            if nav_res.status != "entry_ready":
                result.status = nav_res.status
                result.detail = nav_res.detail
                return result

            if not self.allow_ticket_spend:
                result.status = "entry_ready"
                result.detail = (nav_res.detail + "; stopped before Mulai because ticket spend "
                                 "was not authorised (pass --tap-mulai to allow it)")
                return result

            reading = self._read_tickets_safe()
            if reading is None or not getattr(reading, "known", False) or reading.count is None:
                result.status = "ticket_unknown"
                result.detail = "could not reliably read top-right HUD ticket balance; stopping fail-closed"
                return result

            if result.tickets_start is None:
                result.tickets_start = reading.count
            result.tickets_end = reading.count

            if reading.count <= 0:
                result.status = "completed_no_tickets" if result.rounds_played > 0 else "no_tickets"
                result.detail = (f"ticket balance is 0 after {result.rounds_played} round(s)"
                                 if result.rounds_played > 0
                                 else "ticket balance is 0; no rounds started")
                return result

            if self.validated_recipe_count == 0 and not self.allow_unvalidated_rounds:
                result.status = "blocked_no_validated_recipes"
                result.detail = (f"tickets={reading.count} available, but 0 validated recipes; "
                                 "refusing to burn tickets until Tahap 2 calibration is complete")
                return result

            enter_res = self._run_nav(allow_ticket_spend=True)
            result.nav_last = enter_res.as_dict()
            if not enter_res.gameplay_proven:
                result.status = enter_res.status
                result.detail = enter_res.detail
                return result

            round_summary = self.round_runner()
            result.rounds_played += 1
            result.rounds.append({
                "round": result.rounds_played,
                "tickets_before": reading.count,
                "entry": enter_res.as_dict(),
                "summary": round_summary,
            })

        if self._stop:
            result.status = "stopped"
            result.detail = "emergency stop"
            return result

        # After hitting max_rounds, return cleanly to the entry screen (confirming
        # any Tagihan summary) and capture the ending ticket balance.
        post_nav = self._run_nav(allow_ticket_spend=False)
        result.nav_last = post_nav.as_dict()
        if post_nav.final_state == UNDERSEA_RESTAURANT:
            after_reading = self._read_tickets_safe()
            if after_reading is not None and after_reading.known and after_reading.count is not None:
                result.tickets_end = after_reading.count

        result.status = "completed_max_rounds"
        result.detail = f"completed {result.rounds_played} round(s) (max_rounds={self.max_rounds})"
        return result
