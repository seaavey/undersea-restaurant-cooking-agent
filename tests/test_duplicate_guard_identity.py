"""Duplicate-gesture guard must key on identity, not only on a screen point.

Measured on the 2026-11-23 live round: at t=58.55 the bot served ``fries`` to
``customer_slot_1`` and 0.09 s later the planner asked to serve ``soda`` to the
*same* customer. Both gestures drop on the same ``serve_drop:slot_1`` point, so
the point-only dedupe rejected the soda serve with ``duplicate tap suppressed``
even though it was a different dish — a legitimate action, blocked because the
guard compared coordinates instead of identity.

The guard is still required: a literal repeat of the same (action, target, item)
inside the window must be dropped, which is what stops a double-tap on an
irreversible gesture.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from core.action_executor import ActionExecutor
from core.cooking_scheduler import Action
from core.layout_profile import LayoutProfile
from core.types import Point


class _Controller:
    def __init__(self) -> None:
        self.taps: list[tuple[int, int]] = []

    def screen_size(self) -> tuple[int, int]:
        return 200, 200

    def tap(self, x, y):
        self.taps.append((x, y))


class _Capture:
    """A capture whose frames differ every call, so 'screen changed' is true."""

    def __init__(self) -> None:
        self.n = 0

    def capture(self):
        self.n += 1
        rng = np.random.default_rng(self.n)
        return SimpleNamespace(
            png=b"",
            bgr=rng.integers(0, 255, (200, 200, 3), dtype=np.uint8),
            width=200,
            height=200,
        )


def _executor(controller, capture) -> ActionExecutor:
    return ActionExecutor(controller, capture, LayoutProfile(),
                          config={"dry_run": False, "serve_gesture": "tap"})


def _serve(item: str) -> Action:
    # Same customer => same resolved drop point; only the dish differs.
    return Action("SERVE_CUSTOMER", target_id="customer_slot_1", customer="customer_slot_1",
                  item=item, reason="serve_ready", priority=2)


def _run(executor: ActionExecutor, action: Action):
    return executor.execute(action, obs_view={
        "customers": [{"id": "customer_slot_1", "tap": [100, 100]}],
    })


def test_a_different_dish_to_the_same_customer_is_not_a_duplicate_tap():
    controller, capture = _Controller(), _Capture()
    executor = _executor(controller, capture)

    first = _run(executor, _serve("fries"))
    second = _run(executor, _serve("soda"))

    assert first.error != "duplicate tap suppressed"
    assert second.error != "duplicate tap suppressed", (
        "serving a different dish to the same customer must not be treated as a "
        "duplicate tap: the guard has to compare identity, not just the point"
    )
    assert len(controller.taps) == 2


def test_a_literal_repeat_of_the_same_action_is_still_suppressed():
    controller, capture = _Controller(), _Capture()
    executor = _executor(controller, capture)

    _run(executor, _serve("fries"))
    repeat = _run(executor, _serve("fries"))

    assert repeat.ok is False
    assert repeat.error == "duplicate tap suppressed"
    assert len(controller.taps) == 1, (
        "the double-tap guard must keep dropping an identical repeat gesture"
    )
