"""No Android input: fail-closed executor tests with synthetic controls."""
from types import SimpleNamespace

from core.action_executor import ActionExecutor
from core.cooking_scheduler import Action
from core.layout_profile import LayoutProfile
from core.types import Point


class FakeController:
    def __init__(self):
        self.taps = []
        self.drags = []

    def screen_size(self):
        raise RuntimeError("no screen size")

    def tap(self, x, y):
        self.taps.append((x, y))

    def drag(self, *args):
        self.drags.append(args)


class UnexpectedCapture:
    def capture(self):
        raise AssertionError("unsafe gesture must be refused before capture")


def _execute(controller, frame=None, *, config=None, anchors=None):
    executor = ActionExecutor(
        controller, UnexpectedCapture(), LayoutProfile(),
        config=config, anchors=anchors,
    )
    result = executor.execute(
        Action("SERVE_CUSTOMER", customer="c1", item="burger"),
        obs_view={"customers": [{"id": "c1", "tap": [50, 50]}]},
        frame=frame,
    )
    assert result.ok is False
    assert not controller.taps and not controller.drags
    return result


def test_gesture_blocked_when_screen_size_fails():
    ctrl = FakeController()
    result = _execute(ctrl)
    assert "screen dimensions unavailable" in result.error


def test_gesture_blocked_with_invalid_frame_dimensions():
    ctrl = FakeController()
    frame = SimpleNamespace(width=0, height=0, png=b"")
    result = _execute(ctrl, frame)
    assert "screen dimensions unavailable" in result.error


def test_drag_source_must_be_inside_known_screen_bounds():
    ctrl = FakeController()
    frame = SimpleNamespace(width=100, height=100, png=b"")
    result = _execute(ctrl, frame, config={"serve_gesture": "drag"},
                      anchors={"serve_source": Point(500, 500)})
    assert "outside screen" in result.error
