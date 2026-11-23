"""No Android input: fail-closed executor tests with synthetic controls."""
from types import SimpleNamespace

import numpy as np

from core.action_executor import ActionExecutor
from core.cooking_scheduler import Action
from core.layout_profile import LayoutProfile
from core.types import Point


class FakeController:
    def __init__(self):
        self.taps: list[tuple[int, int]] = []
        self.drags: list[tuple] = []
        self.swipes: list[tuple] = []

    def screen_size(self) -> tuple[int, int]:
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


def test_swipe_shelf_refuses_when_screen_dimensions_are_unknown():
    from core.types import Box

    controller = FakeController()
    profile = LayoutProfile(rois={"inventory": Box(10, 10, 20, 20)})
    executor = ActionExecutor(controller, UnexpectedCapture(), profile, config={"dry_run": False})
    result = executor.swipe_shelf(5, 0)
    assert result.ok is False
    assert controller.swipes == []
    assert "no screen size" in result.error


def test_swipe_shelf_rejects_endpoint_outside_screen():
    from core.types import Box

    class Controller(FakeController):
        def screen_size(self) -> tuple[int, int]:
            return 100, 100
        def swipe(self, *args):
            self.swipes.append(args)

    class Capture:
        def capture(self):
            raise AssertionError("out-of-bounds swipe must be refused before capture")

    controller = Controller()
    controller.swipes = []
    profile = LayoutProfile(rois={"inventory": Box(10, 10, 20, 20)})
    executor = ActionExecutor(controller, Capture(), profile, config={"dry_run": False})
    result = executor.swipe_shelf(500, 0)
    assert result.ok is False
    assert controller.swipes == []


def test_swipe_shelf_requires_inventory_region_change_to_succeed():
    import numpy as np
    from core.screen_capture import encode_png
    from core.types import Box

    class Controller(FakeController):
        def screen_size(self) -> tuple[int, int]:
            return 100, 100
        def swipe(self, *args):
            self.swipes.append(args)

    class Capture:
        def capture(self):
            return SimpleNamespace(png=encode_png(np.zeros((100, 100, 3), dtype=np.uint8)))

    controller = Controller()
    controller.swipes = []
    profile = LayoutProfile(rois={"inventory": Box(10, 10, 20, 20)})
    executor = ActionExecutor(controller, Capture(), profile, config={"dry_run": False})
    result = executor.swipe_shelf(5, 0)
    assert len(controller.swipes) == 1
    assert result.ok is False
    assert "unchanged" in result.error


def test_swipe_shelf_rejects_path_crossing_forbidden_region():
    from core.types import Box

    class Controller(FakeController):
        def screen_size(self) -> tuple[int, int]:
            return 100, 100
        def swipe(self, *args):
            self.swipes.append(args)

    controller = Controller()
    profile = LayoutProfile(rois={"inventory": Box(10, 50, 20, 20)},
                            forbidden=[Box(35, 55, 10, 10)])
    executor = ActionExecutor(controller, UnexpectedCapture(), profile, config={"dry_run": False})
    result = executor.swipe_shelf(50, 0)
    assert result.ok is False
    assert controller.swipes == []
    assert "forbidden" in result.error


def test_swipe_shelf_succeeds_only_when_inventory_region_changes():
    import numpy as np
    from core.screen_capture import encode_png
    from core.types import Box

    class Controller(FakeController):
        def screen_size(self) -> tuple[int, int]:
            return 100, 100
        def swipe(self, *args):
            self.swipes.append(args)

    class Capture:
        def __init__(self):
            self.frames = [np.zeros((100, 100, 3), dtype=np.uint8),
                           np.zeros((100, 100, 3), dtype=np.uint8)]
            self.frames[1][10:30, 10:30] = 255
        def capture(self):
            return SimpleNamespace(png=encode_png(self.frames.pop(0)))

    controller = Controller()
    profile = LayoutProfile(rois={"inventory": Box(10, 10, 20, 20)})
    executor = ActionExecutor(controller, Capture(), profile, config={"dry_run": False})
    result = executor.swipe_shelf(5, 0)
    assert result.ok is True
    assert result.changed is True


def test_start_cooking_verifies_station_region_not_customer_region(monkeypatch):
    import core.action_executor as module
    from core.types import Box

    executor = ActionExecutor(FakeController(), UnexpectedCapture(), LayoutProfile())
    action = Action("START_COOKING", customer="c1", station="grill", item="burger")
    obs = {
        "customers": [{"id": "c1", "box": Box(1, 1, 20, 20).as_dict()}],
        "stations": [{"id": "grill", "box": Box(60, 60, 25, 25).as_dict()}],
    }
    before = SimpleNamespace(png=b"before", bgr=np.zeros((4, 4, 3), dtype=np.uint8))
    after = SimpleNamespace(png=b"after", bgr=np.zeros((4, 4, 3), dtype=np.uint8))
    monkeypatch.setattr(module, "diff_score", lambda *args: 50.0)
    verified_regions = []
    def region_diff(_self, png_a, png_b, box):
        verified_regions.append(box)
        return 0.0
    monkeypatch.setattr(ActionExecutor, "_region_diff", region_diff)
    ok, changed, note = executor._verify(action, obs, before, after)
    assert ok is False
    assert changed is True
    assert verified_regions == [Box(60, 60, 25, 25)]
    assert "target region unchanged" in note


def test_collect_ready_item_verifies_station_region():
    from core.types import Box

    executor = ActionExecutor(FakeController(), UnexpectedCapture(), LayoutProfile())
    action = Action("COLLECT_READY_ITEM", customer="c1", station="oven_2", item="pizza")
    obs = {
        "customers": [{"id": "c1", "box": Box(1, 1, 20, 20).as_dict()}],
        "stations": [{"id": "oven_2", "box": Box(70, 50, 30, 25).as_dict()}],
    }
    assert executor._action_region(action, obs) == Box(70, 50, 30, 25)


def test_select_and_assemble_use_calibrated_rois_only():
    from core.types import Box

    rois = {"ingredient:burger": Box(5, 5, 20, 20), "assembly": Box(30, 30, 20, 20)}
    executor = ActionExecutor(FakeController(), UnexpectedCapture(), LayoutProfile(rois=rois))
    assert executor._action_region(Action("SELECT_INGREDIENT", item="burger"), {}) == rois["ingredient:burger"]
    assert executor._action_region(Action("ASSEMBLE_ORDER", item="burger"), {}) == rois["assembly"]


def test_unknown_target_region_does_not_turn_whole_screen_change_into_success(monkeypatch):
    import core.action_executor as module

    executor = ActionExecutor(
        FakeController(), UnexpectedCapture(), LayoutProfile(),
        config={"frame_diff_threshold": 1.0},
    )
    before = SimpleNamespace(png=b"before", bgr=np.zeros((4, 4, 3), dtype=np.uint8))
    after = SimpleNamespace(png=b"after", bgr=np.zeros((4, 4, 3), dtype=np.uint8))
    executor._action_region = lambda action, obs: None
    executor._region_diff = lambda *args: 0.0
    monkeypatch.setattr(module, "diff_score", lambda *args: 42.0)
    ok, changed, note = executor._verify(Action("START_COOKING", station="grill"), {}, before, after)
    assert ok is False
    assert changed is True
    assert "no target region" in note


def test_drag_source_must_be_inside_known_screen_bounds():
    ctrl = FakeController()
    frame = SimpleNamespace(width=100, height=100, png=b"")
    result = _execute(ctrl, frame, config={"serve_gesture": "drag"},
                      anchors={"serve_source": Point(500, 500)})
    assert "outside screen" in result.error
