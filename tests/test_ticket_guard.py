"""Ticket-guard behaviour, exercised with a fake ADB (no phone involved).

The rules under test are the ones that were verified on a real device and cost
a real ticket if broken:
    * the body never runs past `max_seconds` (watchdog kills even a hung body);
    * the ticket is read back only after the lobby is visible again;
    * a zero/unknown ticket count aborts before any tap.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from core.screen_capture import decode_png, encode_png
from core.ticket_guard import TicketGuard

FIXTURE = Path(__file__).parent / "fixtures" / "real" / "lobby_01.png"


class FakeAdb:
    """Records taps/kills and serves a frame whose button area shows `count`."""

    def __init__(self, count: int | None = 1, lobby_after_kill: bool = True):
        self.count = count
        self.lobby_after_kill = lobby_after_kill
        self.taps: list[tuple[int, int]] = []
        self.kills: list[float] = []
        self.alive = True
        self.t0 = time.monotonic()

    # adb surface used by TicketGuard
    def screencap_png(self) -> bytes:
        if not self.alive and not self.lobby_after_kill:
            return b"not a png"          # mimics the post-kill splash screen
        return FIXTURE.read_bytes()

    def tap(self, x: int, y: int) -> None:
        self.taps.append((int(x), int(y)))
        self.alive = True

    def shell(self, *args: str) -> str:
        if args[:2] == ("am", "force-stop"):
            self.kills.append(time.monotonic() - self.t0)
            self.alive = False
            return ""
        if args[:1] == ("pidof",):
            return "1234" if self.alive else ""
        return ""


@pytest.fixture(scope="module")
def lobby_frame() -> np.ndarray:
    assert FIXTURE.exists(), f"missing fixture {FIXTURE}"
    return decode_png(FIXTURE.read_bytes())


def test_button_box_matches_the_real_fixture(lobby_frame):
    """The hard-coded button box must sit on the real Mulai button."""
    guard = TicketGuard(adb=FakeAdb())
    b = guard.button_box
    assert b.x2 <= lobby_frame.shape[1] and b.y2 <= lobby_frame.shape[0]
    assert guard.read_ticket().digit_box is not None


def test_poll_until_never_starts_an_iteration_past_the_deadline():
    guard = TicketGuard(adb=FakeAdb())
    deadline = time.monotonic() + 0.65
    starts: list[float] = []

    def slow_body(deadline: float) -> None:
        starts.append(time.monotonic())
        time.sleep(0.3)

    out = guard.poll_until(deadline, slow_body, poll=0.0, margin=0.05)
    assert out["iterations"] == len(starts) >= 1
    assert all(t <= deadline for t in starts)
    # a 0.3 s body fits twice in 0.65 s but never a third time
    assert out["iterations"] <= 2


def test_watchdog_kills_a_hung_body_at_the_budget():
    adb = FakeAdb(lobby_after_kill=False)   # screencaps stay cheap
    guard = TicketGuard(adb=adb, kill_enabled=True)
    released = threading.Event()

    def hung(deadline: float):
        released.wait(5.0)          # ignores its deadline on purpose
        return "escaped"

    t0 = time.monotonic()
    result = guard.start_bounded(hung, max_seconds=1.0, entry_timeout=0.2, await_lobby=0.0)
    elapsed = time.monotonic() - t0
    released.set()

    assert result.killed
    assert adb.kills, "watchdog must force-stop the package"
    # The watchdog fires at the deadline; the measured kill stamp (taken from
    # the fake's own clock) must sit at or just past the 1.0 s budget.
    assert adb.kills[0] <= 2.0, adb.kills
    assert any("watchdog force-stop" in e for e in result.events), result.events
    # start_bounded must return at the deadline even though the body never did
    assert elapsed < 4.0, elapsed
    assert any("abandoned" in e or "watchdog" in e for e in result.events), result.events


def test_body_finishing_early_still_kills_once():
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb, kill_enabled=True)

    result = guard.start_bounded(lambda deadline: "done", max_seconds=5.0,
                                 entry_timeout=0.3, await_lobby=0.0)
    assert result.body_result == "done"
    assert len(adb.kills) == 1, adb.kills
    assert any("watchdog" not in e for e in result.events)


def test_ticket_read_after_force_stop_waits_for_lobby():
    """Reading right after the kill fails on real devices; wait_for_lobby retries."""
    adb = FakeAdb(lobby_after_kill=True)

    class SlowLobbyAdb(FakeAdb):
        def __init__(self) -> None:
            super().__init__(lobby_after_kill=True)
            self.calls = 0

        def screencap_png(self) -> bytes:
            self.calls += 1
            if self.calls <= 2:
                return b"not a png"      # transition frames
            return FIXTURE.read_bytes()

    slow = SlowLobbyAdb()
    guard = TicketGuard(adb=slow)
    reading = guard.wait_for_lobby(timeout=10.0, poll=0.05)
    # lobby_01.png shows 49 tickets in the top-right HUD balance ('1' on Mulai is only the round cost).
    assert reading is not None and reading.count == 49


def test_wait_for_lobby_times_out_without_lying():
    class Dead(FakeAdb):
        def screencap_png(self) -> bytes:
            return b"nothing"

    guard = TicketGuard(adb=Dead())
    assert guard.wait_for_lobby(timeout=0.3, poll=0.05) is None


def test_passive_mode_never_kills_the_game():
    """Default policy: recording stops at the deadline, the game keeps running."""
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb)          # kill_enabled defaults to False

    seen: list[float] = []
    result = guard.start_passive(lambda deadline: seen.append(deadline), max_seconds=1.0)

    assert result.killed is False
    assert adb.kills == [], "passive mode must not force-stop the game"
    assert seen, "body never ran"
    assert result.detail.startswith("passive window completed")


def test_force_stop_is_refused_unless_enabled():
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb)
    assert guard.force_stop() is False
    assert adb.kills == []
    assert guard.force_stop(force=True) is True
    assert adb.kills


def test_ticket_guard_kill_must_be_opted_in():
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb, kill_enabled=True)
    result = guard.start_bounded(lambda deadline: "ok", max_seconds=5.0,
                                 entry_timeout=0.1, await_lobby=0.0)
    assert result.killed is True
    assert adb.kills, "kill_enabled=True must still be able to stop the app"


def test_bounded_refused_stop_does_not_claim_killed():
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb, kill_enabled=False)
    result = guard.start_bounded(lambda deadline: "done", max_seconds=1.0,
                                 entry_timeout=0.0, await_lobby=0.0)
    assert result.killed is False
    assert adb.kills == []
    assert any("force-stop" in e and "refused" in e for e in result.events)


def test_watchdog_refused_stop_does_not_claim_killed():
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb, kill_enabled=False)
    release = threading.Event()
    try:
        result = guard.start_bounded(lambda deadline: release.wait(2.0),
                                     max_seconds=0.3, entry_timeout=0.0,
                                     await_lobby=0.0)
    finally:
        release.set()
    assert result.killed is False
    assert adb.kills == []
    assert any("watchdog force-stop" in e and "refused" in e for e in result.events)


def test_start_passive_refuses_unknown_or_empty_ticket_before_tapping(monkeypatch):
    from core.ticket_guard import TicketReading

    for reading in (TicketReading(None, 0.0), TicketReading(0, 0.9), None):
        adb = FakeAdb(lobby_after_kill=False)
        guard = TicketGuard(adb=adb)
        guard.read_ticket = lambda reading=reading: reading
        body_calls = []
        result = guard.start_passive(lambda deadline: body_calls.append(deadline), max_seconds=1.0)
        assert result.started is False
        assert adb.taps == []
        assert body_calls == []


def test_start_passive_refuses_ticket_read_error_before_tapping():
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb)
    def fail_read():
        raise RuntimeError("read failed")
    guard.read_ticket = fail_read
    result = guard.start_passive(lambda deadline: None, max_seconds=1.0)
    assert result.started is False
    assert adb.taps == []


def test_start_passive_without_tap_does_not_require_ticket():
    adb = FakeAdb(lobby_after_kill=True)
    guard = TicketGuard(adb=adb)
    def fail_read():
        raise AssertionError("no ticket read needed when not starting")
    guard.read_ticket = fail_read
    result = guard.start_passive(lambda deadline: "observed", max_seconds=0.1, tap_mulai=False)
    assert result.started is True
    assert result.body_result == "observed"
    assert adb.taps == []


def test_start_bounded_refuses_unknown_or_empty_ticket_before_tapping():
    from core.ticket_guard import TicketReading

    for reading in (TicketReading(None, 0.0), TicketReading(0, 0.9), None):
        adb = FakeAdb(lobby_after_kill=False)
        guard = TicketGuard(adb=adb, kill_enabled=True)
        guard.read_ticket = lambda reading=reading: reading
        result = guard.start_bounded(lambda deadline: None, max_seconds=1.0)
        assert result.started is False
        assert adb.taps == []


def test_start_bounded_refuses_ticket_read_error_before_tapping():
    adb = FakeAdb(lobby_after_kill=False)
    guard = TicketGuard(adb=adb, kill_enabled=True)
    def fail_read():
        raise RuntimeError("read failed")
    guard.read_ticket = fail_read
    result = guard.start_bounded(lambda deadline: None, max_seconds=1.0)
    assert result.started is False
    assert adb.taps == []


def test_failed_force_stop_is_not_reported_as_killed():
    class BrokenStop(FakeAdb):
        def shell(self, *args):
            if args[:2] == ("am", "force-stop"):
                raise RuntimeError("adb shell unavailable")
            return super().shell(*args)

    guard = TicketGuard(adb=BrokenStop(lobby_after_kill=False), kill_enabled=True)
    result = guard.start_bounded(lambda deadline: "done", max_seconds=1.0,
                                 entry_timeout=0.0, await_lobby=0.0)
    assert result.killed is False
    assert any("force-stop" in e and "failed" in e for e in result.events)

