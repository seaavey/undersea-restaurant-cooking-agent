"""The executor must journal an intent *before* it sends the gesture.

``tests/test_action_journal.py`` proves the journal's own semantics. This file
proves the production path actually uses it, in the only order that survives a
crash: intent on disk, then the gesture, then the verdict.

Without this, the journal could be correct and entirely unwired, which is the
failure mode that leaves a crash-after-tap unaccounted for.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from core.action_executor import ActionExecutor
from core.action_journal import ActionJournal
from core.cooking_scheduler import Action
from core.layout_profile import LayoutProfile
from core.types import Point


class _Controller:
    """Records the order of calls relative to journal writes."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.taps: list[tuple[int, int]] = []

    def screen_size(self) -> tuple[int, int]:
        return 200, 200

    def tap(self, x, y):
        self.events.append("gesture")
        self.taps.append((x, y))


class _Capture:
    def __init__(self) -> None:
        self.n = 0

    def capture(self):
        self.n += 1
        rng = np.random.default_rng(self.n)
        return SimpleNamespace(png=b"", bgr=rng.integers(0, 255, (200, 200, 3),
                                                         dtype=np.uint8),
                               width=200, height=200)


class _TracingJournal(ActionJournal):
    def __init__(self, path, events: list[str]) -> None:
        super().__init__(path)
        self.events = events

    def note_intent(self, *a, **k):
        self.events.append("intent")
        super().note_intent(*a, **k)

    def note_dispatched(self, *a, **k):
        self.events.append("dispatched")
        super().note_dispatched(*a, **k)

    def note_verified(self, *a, **k):
        self.events.append("verified")
        super().note_verified(*a, **k)


def _execute_with_journal(tmp_path):
    events: list[str] = []
    journal = _TracingJournal(tmp_path / "journal.jsonl", events)
    controller = _Controller(events)
    executor = ActionExecutor(controller, _Capture(), LayoutProfile(),
                              config={"dry_run": False, "serve_gesture": "tap"},
                              journal=journal)
    action = Action("SERVE_CUSTOMER", target_id="customer_slot_0",
                    customer="customer_slot_0", item="burger", reason="serve_ready")
    executor.execute(action, obs_view={"customers": [{"id": "customer_slot_0",
                                                      "tap": [100, 100]}]})
    return events, journal, controller


def test_the_intent_is_written_before_the_gesture_is_sent(tmp_path):
    events, _journal, controller = _execute_with_journal(tmp_path)

    assert controller.taps, "the gesture should still be dispatched"
    assert events.index("intent") < events.index("gesture"), (
        "the intent must reach disk before the tap: a crash between those two "
        f"points is exactly the unaccounted case (order: {events})"
    )


def test_the_executor_records_visual_evidence_without_a_serve_verdict(tmp_path):
    _, journal, _ = _execute_with_journal(tmp_path)
    records = journal.records()
    assert [r["stage"] for r in records] == ["intent", "dispatched", "visual"]
    assert len({r["action_id"] for r in records}) == 1
    assert journal.unresolved()[0]["verified"] is None


def test_an_executor_without_a_journal_still_works(tmp_path):
    """Instrumentation must be inert when absent."""
    controller = _Controller([])
    executor = ActionExecutor(controller, _Capture(), LayoutProfile(),
                              config={"dry_run": False, "serve_gesture": "tap"})
    action = Action("SERVE_CUSTOMER", target_id="customer_slot_0",
                    customer="customer_slot_0", item="burger")
    result = executor.execute(action, obs_view={"customers": [{"id": "customer_slot_0",
                                                              "tap": [100, 100]}]})
    assert len(controller.taps) == 1
    assert result.ok is False or result.ok is True  # no crash, no journal requirement


class _ExplodingCapture:
    """Raises on every post-gesture capture, like the CV crash did."""

    def capture(self):
        # This is the real shape of attempt 1's death: the gesture had already
        # been sent and the post-tap verification frame blew up.
        raise RuntimeError("cv2.error: !buf.empty()")


def test_a_crash_after_the_tap_is_journaled_as_dispatch_uncertain(tmp_path):
    """The attempt-1 boundary: tapped, then died before verification.

    The journal must say "the input may have landed", not "nothing happened".
    Reporting `not_dispatched` here is what would justify an automatic retry of an
    irreversible, ticketed gesture.

    ``TAP_MULAI`` is not dispatched through `ActionExecutor` (the navigator taps it
    directly), so this drives the same code path with a station action; the
    journal contract under test is identical regardless of action type.
    """
    journal = ActionJournal(tmp_path / "journal.jsonl")
    controller = _Controller([])
    executor = ActionExecutor(controller, _ExplodingCapture(), LayoutProfile(),
                              config={"dry_run": False, "serve_gesture": "tap"},
                              anchors={"station:grill": Point(100, 100)},
                              journal=journal)
    action = Action("COLLECT_READY_ITEM", target_id="station:grill",
                    station="grill", item="patty", reason="burn_prevention")
    # A pre-gesture frame is supplied, so the only capture that can fail is the
    # POST-gesture verification frame — exactly where attempt 1 died.
    rng = np.random.default_rng(7)
    pre_frame = SimpleNamespace(png=b"", bgr=rng.integers(0, 255, (200, 200, 3),
                                                         dtype=np.uint8),
                                width=200, height=200)
    result = executor.execute(action, obs_view={}, frame=pre_frame)
    assert result.dispatched and not result.ok

    assert len(controller.taps) == 1, "the gesture must have been dispatched first"
    [entry] = journal.unresolved()
    assert entry["action_type"] == "COLLECT_READY_ITEM"
    assert entry["outcome"] == "dispatch_unknown", (
        "a raise after the tap must be recorded as an uncertain dispatch; "
        f"recorded stages were {[r['stage'] for r in journal.records()]}"
    )


def test_a_refused_gesture_has_no_dispatch_record(tmp_path):
    journal = ActionJournal(tmp_path / "journal.jsonl")
    controller = _Controller([])
    executor = ActionExecutor(controller, _Capture(), LayoutProfile(),
                              config={"dry_run": False}, journal=journal)
    action = Action("SERVE_CUSTOMER", customer="customer_slot_0", item="burger")
    result = executor.execute(action, obs_view={"customers": [{"id": "customer_slot_0",
                                                              "tap": [200, 200]}]})
    assert not result.dispatched
    assert not controller.taps
    assert journal.records() == []


def test_dry_run_has_an_action_id_but_no_physical_dispatch_event(tmp_path):
    journal = ActionJournal(tmp_path / "journal.jsonl")
    controller = _Controller([])
    controller.dry_run = True
    executor = ActionExecutor(controller, _Capture(), LayoutProfile(), journal=journal)
    action = Action("SERVE_CUSTOMER", customer="customer_slot_0", item="burger")
    result = executor.execute(action, obs_view={"customers": [{"id": "customer_slot_0",
                                                              "tap": [100, 100]}]})
    assert result.action_id
    assert not result.dispatched
    assert journal.records() == []
