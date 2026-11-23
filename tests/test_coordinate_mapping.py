"""Frame → display coordinate mapping, and the executor's use of it.

scrcpy may downscale (`--max-size`), and a future backend may crop. Taps go to
the phone in display pixels, so a frame pixel that is not provably mappable must
become a refusal — never a plausible-looking guess. These tests pin both the
arithmetic and the fail-closed behaviour at the executor boundary.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.action_executor import ActionExecutor
from core.cooking_scheduler import Action
from core.geometry import CoordinateError, FrameMapper, mapper_for
from core.layout_profile import LayoutProfile
from core.types import Box, Point


# ------------------------------------------------------------------ arithmetic
def test_identity_mapping_returns_the_input_unchanged():
    mapper = FrameMapper(1612, 720, 1612, 720)
    assert mapper.identical
    point = Point(1234, 567)
    assert mapper.map_point(point) == point
    assert mapper.map_box(Box(1234, 567, 40, 30)) == Box(1234, 567, 40, 30)


def test_downscaled_frame_maps_to_display_pixels():
    """A 960x429 stream of a 1612x720 screen maps back to the same relative point."""
    mapper = FrameMapper(960, 429, 1612, 720)
    sx, sy = mapper.scale()
    mapped = mapper.map_point(Point(480, 214))
    assert mapped.x == int(480 * sx)
    assert mapped.y == int(214 * sy)
    assert 0 <= mapped.x < 1612 and 0 <= mapped.y < 720


def test_box_mapping_preserves_geometry_and_clips_to_the_display():
    mapper = FrameMapper(806, 360, 1612, 720)  # exactly half
    box = mapper.map_box(Box(400, 100, 20, 20))
    assert box == Box(800, 200, 40, 40)
    edge = mapper.map_box(Box(800, 350, 40, 40))  # off the right/bottom edge
    assert edge.x2 <= 1612 and edge.y2 <= 720


def test_mapped_point_never_leaves_the_display():
    mapper = FrameMapper(403, 180, 1612, 720)  # exactly a quarter, so aspect holds
    for x in (0, 402):
        for y in (0, 179):
            mapped = mapper.map_point(Point(x, y))
            assert 0 <= mapped.x < 1612 and 0 <= mapped.y < 720


# --------------------------------------------------------------- fail closed
def test_unknown_frame_size_refuses_instead_of_guessing():
    with pytest.raises(CoordinateError, match="frame size unknown"):
        FrameMapper(0, 0, 1612, 720).map_point(Point(10, 10))


def test_unknown_display_size_refuses_instead_of_guessing():
    with pytest.raises(CoordinateError, match="display size unknown"):
        FrameMapper(1612, 720, 0, 0).map_point(Point(10, 10))


def test_point_outside_the_frame_is_refused():
    with pytest.raises(CoordinateError, match="outside frame"):
        FrameMapper(960, 429, 1612, 720).map_point(Point(1000, 10))


def test_aspect_mismatch_is_refused_because_cropping_is_unproven():
    """A letterboxed/cropped frame cannot be mapped by pure scaling."""
    mapper = FrameMapper(960, 720, 1612, 720)
    with pytest.raises(CoordinateError, match="different aspect ratio"):
        mapper.map_point(Point(480, 360))
    assert mapper.describe()["valid"] is False


def test_mapper_for_reports_none_when_the_display_size_is_unknown():
    frame = SimpleNamespace(width=1612, height=720)
    assert mapper_for(frame, None) is None


def test_description_is_auditable():
    described = FrameMapper(806, 360, 1612, 720).describe()
    assert described == {"frame": [806, 360], "display": [1612, 720],
                         "scale": [2.0, 2.0], "identity": False, "valid": True}


# ------------------------------------------------------- executor integration
class RecordingController:
    def __init__(self, screen_size: tuple[int, int] = (1612, 720)):
        self.taps: list[tuple[int, int]] = []
        self._screen = screen_size

    def screen_size(self):
        return self._screen

    def tap(self, x, y, duration_ms=40):
        self.taps.append((int(x), int(y)))
        return SimpleNamespace(ok=True, duration=0.0)


class StaticCapture:
    def __init__(self, frame):
        self.frame = frame

    def capture(self):
        return self.frame


def _executor(controller, frame, profile=None, config=None):
    return ActionExecutor(
        controller, StaticCapture(frame), profile or LayoutProfile(),
        config=config or {"dry_run": False},
        anchors={},
    )


def _frame(width: int, height: int, meta: dict | None = None):
    return SimpleNamespace(width=width, height=height, png=b"", bgr=None, meta=meta or {})


def test_executor_taps_in_display_pixels_when_the_frame_was_downscaled(monkeypatch):
    """A 960x429 frame must never send a 960-space coordinate to a 1612 screen."""
    controller = RecordingController((1612, 720))
    frame = _frame(960, 429, {"display_size": [1612, 720]})
    executor = _executor(controller, frame)
    executor._verify = lambda *a, **kw: (True, True, "")

    result = executor.execute(
        Action("SERVE_CUSTOMER", customer="c1", item="burger"),
        obs_view={"customers": [{"id": "c1", "tap": [480, 214]}]},
        frame=frame,
    )

    assert result.visual_ok is True and result.ok is False
    assert controller.taps, "the mapped tap must be sent"
    x, y = controller.taps[0]
    assert (x, y) != (480, 214), "frame coordinates must not be sent verbatim"
    assert x == int(480 * (1612 / 960))
    assert 0 <= x < 1612 and 0 <= y < 720


def test_executor_refuses_when_the_frame_transform_cannot_be_proven():
    controller = RecordingController((1612, 720))
    # 960x720 against a 1612x720 display: aspect differs, so cropping is implied
    # and the offset is unknown. A tap here would land on the wrong control.
    frame = _frame(960, 720, {"display_size": [1612, 720]})
    executor = _executor(controller, frame)

    result = executor.execute(
        Action("SERVE_CUSTOMER", customer="c1", item="burger"),
        obs_view={"customers": [{"id": "c1", "tap": [480, 360]}]},
        frame=frame,
    )

    assert result.ok is False
    assert "different aspect ratio" in result.error
    assert controller.taps == []


def test_executor_uses_frame_space_unchanged_when_no_display_size_is_declared():
    """The calibrated itel path: frame pixels already are display pixels."""
    controller = RecordingController((1612, 720))
    frame = _frame(1612, 720)
    executor = _executor(controller, frame)
    executor._verify = lambda *a, **kw: (True, True, "")

    executor.execute(
        Action("SERVE_CUSTOMER", customer="c1", item="burger"),
        obs_view={"customers": [{"id": "c1", "tap": [700, 300]}]},
        frame=frame,
    )

    assert controller.taps == [(700, 300)]


def test_mapped_tap_is_still_checked_against_forbidden_regions():
    """Mapping must not be a way around the safety guard."""
    class GuardedProfile(LayoutProfile):
        def is_forbidden(self, x, y, width, height):
            return True

    controller = RecordingController((1612, 720))
    frame = _frame(806, 360, {"display_size": [1612, 720]})
    executor = _executor(controller, frame, profile=GuardedProfile())

    result = executor.execute(
        Action("SERVE_CUSTOMER", customer="c1", item="burger"),
        obs_view={"customers": [{"id": "c1", "tap": [400, 180]}]},
        frame=frame,
    )

    assert result.ok is False
    assert "forbidden region" in result.error
    assert controller.taps == []


def test_mapped_tap_outside_the_display_is_refused():
    controller = RecordingController((1612, 720))
    # Same aspect ratio (403x180 is exactly a quarter of 1612x720), so geometry
    # is provable — the refusal here is specifically the out-of-frame point.
    frame = _frame(403, 180, {"display_size": [1612, 720]})
    executor = _executor(controller, frame)

    result = executor.execute(
        Action("SERVE_CUSTOMER", customer="c1", item="burger"),
        obs_view={"customers": [{"id": "c1", "tap": [5000, 5000]}]},
        frame=frame,
    )

    assert result.ok is False
    assert "outside frame" in result.error
    assert controller.taps == []
