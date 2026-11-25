"""Tests for fail-closed multi-round SessionOrchestrator."""

from __future__ import annotations

from core.game_navigator import (GAMEPLAY_CONFIRMED, ROUND_END,
                                 UNDERSEA_RESTAURANT, NavResult, Step)
from core.session_orchestrator import SessionOrchestrator
from core.ticket_guard import TicketReading


class ScriptedNavigator:
    """Mimics GameNavigator across multi-round navigation and entry."""

    def __init__(self, pre_round_results=None, enter_results=None):
        self.allow_ticket_spend = False
        self.pre_round_results = list(pre_round_results or [])
        self.enter_results = list(enter_results or [])
        self.calls: list[bool] = []
        self.stopped = False

    def emergency_stop(self) -> None:
        self.stopped = True

    def run(self) -> NavResult:
        self.calls.append(bool(self.allow_ticket_spend))
        if self.allow_ticket_spend:
            if self.enter_results:
                return self.enter_results.pop(0)
            return NavResult(
                status="reached",
                final_state=GAMEPLAY_CONFIRMED,
                reached=True,
                gameplay_proven=True,
                ticket_spent=True,
                steps=[Step(1, UNDERSEA_RESTAURANT, GAMEPLAY_CONFIRMED, "TAP_MULAI", "ok", tapped=True)],
            )
        if self.pre_round_results:
            return self.pre_round_results.pop(0)
        return NavResult(
            status="entry_ready",
            final_state=UNDERSEA_RESTAURANT,
            steps=[Step(1, ROUND_END, UNDERSEA_RESTAURANT, "CONFIRM_ROUND_END", "ok", tapped=True)],
        )


def test_orchestrator_stops_cleanly_when_ticket_balance_is_zero():
    nav = ScriptedNavigator(
        pre_round_results=[NavResult(status="entry_ready", final_state=UNDERSEA_RESTAURANT)]
    )
    rounds = []
    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: TicketReading(0, 0.92, source="hud_balance"),
        round_runner=lambda: rounds.append("ran") or {},
        validated_recipe_count=1,
        dry_run=False,
        until_empty=True,
        allow_ticket_spend=True,
    )
    res = orch.run()
    assert res.status == "no_tickets"
    assert res.rounds_played == 0
    assert rounds == []
    assert nav.calls == [False]  # never entered with allow_ticket_spend=True


def test_orchestrator_fails_closed_when_ticket_balance_is_unknown():
    nav = ScriptedNavigator(
        pre_round_results=[NavResult(status="entry_ready", final_state=UNDERSEA_RESTAURANT)]
    )
    rounds = []
    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: TicketReading(None, 0.0, source="none"),
        round_runner=lambda: rounds.append("ran") or {},
        validated_recipe_count=1,
        dry_run=False,
        allow_ticket_spend=True,
    )
    res = orch.run()
    assert res.status == "ticket_unknown"
    assert res.rounds_played == 0
    assert rounds == []
    assert nav.calls == [False]


def test_orchestrator_blocks_live_play_when_no_validated_recipes():
    nav = ScriptedNavigator(
        pre_round_results=[NavResult(status="entry_ready", final_state=UNDERSEA_RESTAURANT)]
    )
    rounds = []
    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: TicketReading(43, 0.90, source="hud_balance"),
        round_runner=lambda: rounds.append("ran") or {},
        validated_recipe_count=0,
        dry_run=False,
        until_empty=True,
        allow_ticket_spend=True,
    )
    res = orch.run()
    assert res.status == "blocked_no_validated_recipes"
    assert res.tickets_start == 43
    assert res.rounds_played == 0
    assert rounds == []
    assert nav.calls == [False]


def test_orchestrator_dry_run_navigates_reads_tickets_and_never_taps_mulai():
    nav = ScriptedNavigator(
        pre_round_results=[NavResult(status="entry_ready", final_state=UNDERSEA_RESTAURANT)]
    )
    rounds = []
    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: TicketReading(43, 0.90, source="hud_balance"),
        round_runner=lambda: rounds.append("ran") or {},
        validated_recipe_count=1,
        dry_run=True,
        until_empty=True,
    )
    res = orch.run()
    assert res.status == "dry_run"
    assert res.tickets_start == 43
    assert res.rounds_played == 0
    assert rounds == []
    assert nav.calls == [False]


def test_orchestrator_stops_at_entry_without_ticket_spend_authorisation():
    nav = ScriptedNavigator(
        pre_round_results=[NavResult(status="entry_ready", final_state=UNDERSEA_RESTAURANT)]
    )
    ticket_reads = []
    rounds = []
    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: ticket_reads.append("read") or TicketReading(
            43, 0.90, source="hud_balance"
        ),
        round_runner=lambda: rounds.append("ran") or {},
        validated_recipe_count=1,
        dry_run=False,
    )

    res = orch.run()

    assert res.status == "entry_ready"
    assert res.rounds_played == 0
    assert ticket_reads == []
    assert rounds == []
    assert nav.calls == [False]


def test_orchestrator_until_empty_plays_exact_rounds_until_zero_and_confirms_tagihan():
    tickets = [2, 1, 0]
    pre = [
        NavResult(status="entry_ready", final_state=UNDERSEA_RESTAURANT),
        NavResult(
            status="entry_ready",
            final_state=UNDERSEA_RESTAURANT,
            steps=[Step(1, ROUND_END, UNDERSEA_RESTAURANT, "CONFIRM_ROUND_END", "ok", tapped=True)],
        ),
        NavResult(
            status="entry_ready",
            final_state=UNDERSEA_RESTAURANT,
            steps=[Step(1, ROUND_END, UNDERSEA_RESTAURANT, "CONFIRM_ROUND_END", "ok", tapped=True)],
        ),
    ]
    nav = ScriptedNavigator(pre_round_results=pre)
    rounds = []

    def run_round():
        rounds.append(len(rounds) + 1)
        return {"served": 3}

    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: TicketReading(tickets.pop(0), 0.91, source="hud_balance"),
        round_runner=run_round,
        validated_recipe_count=1,
        dry_run=False,
        until_empty=True,
        allow_ticket_spend=True,
    )
    res = orch.run()
    assert res.status == "completed_no_tickets"
    assert res.rounds_played == 2
    assert res.tickets_start == 2
    assert res.tickets_end == 0
    assert rounds == [1, 2]
    assert nav.calls == [False, True, False, True, False]


def test_orchestrator_respects_max_rounds_cap_even_with_remaining_tickets():
    tickets = [43, 42, 41]
    nav = ScriptedNavigator()
    rounds = []

    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: TicketReading(tickets.pop(0), 0.90, source="hud_balance"),
        round_runner=lambda: rounds.append(1) or {"served": 1},
        validated_recipe_count=1,
        dry_run=False,
        max_rounds=1,
        until_empty=False,
        allow_ticket_spend=True,
    )
    res = orch.run()
    assert res.status == "completed_max_rounds"
    assert res.rounds_played == 1
    assert res.tickets_start == 43
    assert res.tickets_end == 42
    assert rounds == [1]
    assert nav.calls == [False, True, False]


def test_orchestrator_stops_fail_closed_on_unknown_screen():
    nav = ScriptedNavigator(
        pre_round_results=[NavResult(status="unknown_screen", final_state="UNKNOWN", detail="mystery")]
    )
    rounds = []
    orch = SessionOrchestrator(
        nav,
        ticket_reader=lambda: TicketReading(43, 0.90, source="hud_balance"),
        round_runner=lambda: rounds.append(1) or {},
        validated_recipe_count=1,
        dry_run=False,
    )
    res = orch.run()
    assert res.status == "unknown_screen"
    assert res.rounds_played == 0
    assert rounds == []
