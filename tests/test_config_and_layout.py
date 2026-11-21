import time

import pytest

from core.config import DEFAULT_CONFIG, load_config, load_env_file
from core.layout_profile import LayoutProfile, ROI_NAMES
from core.types import Box, Detection, FrameRecord, Point
from core.timing import RateLimiter, hash_bytes


def test_defaults_load_without_file(tmp_path):
    cfg = load_config(None)
    assert cfg.get("runtime.dry_run") is True
    assert cfg.get("jev.providers.opencode.model") == "jev-1.13-free"
    assert cfg.get("jev.providers.codiv.model") == "openjev-latest"
    assert cfg.get("jev.providers.codiv-visual.model") == "clef-flash-1.0"


def test_yaml_override_and_merge(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("runtime:\n  tick_seconds: 1.0\ndevice:\n  serial: abc\n", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.get("runtime.tick_seconds") == 1.0
    assert cfg.get("device.serial") == "abc"
    # untouched nested defaults survive the merge
    assert cfg.get("jev.providers.opencode.base_url", "").startswith("https://opencode.ai")


def test_missing_config_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml")


def test_overrides_are_immutable_merge():
    cfg = load_config(None)
    other = cfg.with_overrides({"vision": {"confidence_threshold": 0.9}})
    assert cfg.get("vision.confidence_threshold") == 0.78
    assert other.get("vision.confidence_threshold") == 0.9


def test_env_file_does_not_override_existing(monkeypatch, tmp_path):
    monkeypatch.setenv("ALREADY_SET", "keep")
    p = tmp_path / ".env"
    p.write_text("ALREADY_SET=nope\nNEW_KEY=value\n# comment\n", encoding="utf-8")
    found = load_env_file(p)
    import os

    assert os.environ["ALREADY_SET"] == "keep"
    assert found["NEW_KEY"] == "value"
    assert os.environ["NEW_KEY"] == "value"
    monkeypatch.delenv("NEW_KEY", raising=False)


def test_box_geometry_and_scaling():
    box = Box(10, 20, 100, 50)
    assert box.center == Point(60, 45)
    assert box.x2 == 110 and box.y2 == 70
    assert box.as_dict() == {"x": 10, "y": 20, "w": 100, "h": 50}
    assert Box(0, 0, 10, 10).clip(5, 5).as_tuple() == (0, 0, 5, 5)
    assert Box.bounding([Box(0, 0, 2, 2), Box(5, 5, 2, 2)]) == Box(0, 0, 7, 7)


def test_profile_scales_rois_between_resolutions():
    prof = LayoutProfile(base_width=1080, base_height=2400,
                         rois={"customers": Box(100, 1000, 800, 400)})
    scaled = prof.scaled_roi("customers", 720, 1600)
    assert scaled == Box(66, 666, 533, 266)
    assert not prof.matches_resolution(720, 1600)
    assert prof.needs_rotation(2400, 1080) is True


def test_profile_forbidden_hit_testing():
    prof = LayoutProfile(base_width=100, base_height=200, forbidden=[Box(50, 100, 40, 40)])
    assert prof.is_forbidden(60, 110, 100, 200)
    assert not prof.is_forbidden(10, 10, 100, 200)
    # scales up with the screen
    assert prof.is_forbidden(120, 220, 200, 400)


def test_profile_yaml_roundtrip(tmp_path):
    prof = LayoutProfile(base_width=720, base_height=1280,
                         rois={n: Box(1, 2, 3, 4) for n in ROI_NAMES[:3]},
                         anchors={"assembly": Box(5, 6, 7, 8)},
                         forbidden=[Box(9, 9, 9, 9)])
    path = prof.save(tmp_path / "p.yaml")
    back = LayoutProfile.load(path)
    assert back.base_width == 720
    assert back.rois == prof.rois
    assert back.forbidden == prof.forbidden


def test_rate_limiter_budget_and_wait():
    class FakeClock:
        def __init__(self):
            self.t = 0.0

        def now(self):
            return self.t

    c = FakeClock()
    rl = RateLimiter(max_calls=2, period=10, clock=c)
    assert rl.allow() and rl.allow()
    assert not rl.allow()
    assert rl.wait_time() == 10
    c.t = 10.1
    assert rl.allow()


def test_frame_record_meta_roundtrip():
    rec = FrameRecord(png=b"\x89PNG", timestamp=1.0, width=10, height=20, meta={"a": 1})
    again = FrameRecord.from_dict(rec.as_dict(), rec.png)
    assert again.width == 10 and again.height == 20 and again.meta == {"a": 1}


def test_detection_serialises():
    d = Detection(kind="template", label="order:burger", confidence=0.9123,
                  box=Box(1, 2, 3, 4), point=Point(2, 4), extra={"scale": 1.0})
    out = d.as_dict()
    assert out["label"] == "order:burger"
    assert out["confidence"] == 0.9123
    assert out["box"] == {"x": 1, "y": 2, "w": 3, "h": 4}


def test_hash_is_stable():
    assert hash_bytes(b"abc") == hash_bytes(b"abc")
    assert hash_bytes(b"abc") != hash_bytes(b"abd")
