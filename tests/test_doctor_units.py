"""`main.py doctor` must report units correctly.

A freshness limit is a safety threshold: the agent refuses to act on a frame
older than it. Reporting `0.75` under a `_ms` key reads as three-quarters of a
millisecond when it is really 750 ms, i.e. the operator is told the guard is
~1000x stricter than it is. The key must name the unit it actually carries.
"""

from __future__ import annotations

import main


class _Config:
    def __init__(self, values: dict):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


def test_freshness_limit_is_reported_in_seconds_not_mislabelled_as_ms():
    cfg = _Config({
        "capture.backend": "adb",
        "capture.buffer.max_frame_age_seconds": 0.75,
        "capture.async_capture": False,
        "capture.fallback.enabled": False,
        "device.adb_path": "adb",
    })
    info = main.capture_health(cfg)

    assert "freshness_max_age_ms" not in info, (
        "0.75 seconds must not be reported under a _ms key: a reader would see "
        "0.75 ms and believe the staleness guard is 1000x stricter than it is"
    )
    assert info["freshness_max_age_seconds"] == 0.75


def test_an_unset_freshness_limit_is_reported_as_none_not_zero():
    """`null` means "no host-age check"; 0 would mean "reject every frame"."""
    cfg = _Config({"capture.backend": "adb", "device.adb_path": "adb"})
    info = main.capture_health(cfg)
    assert info["freshness_max_age_seconds"] is None


def test_unknown_backend_is_reported_as_unusable_with_a_reason():
    cfg = _Config({"capture.backend": "screencap_magic", "device.adb_path": "adb"})
    info = main.capture_health(cfg)
    assert info["usable"] is False
    assert any("unknown capture.backend" in p for p in info["problems"])


def test_scrcpy_backend_without_a_calibrated_profile_is_refused():
    """A downscaled frame would corrupt every tap coordinate, so this fails closed."""
    cfg = _Config({
        "capture.backend": "scrcpy",
        "capture.scrcpy_path": "scrcpy",
        "capture.scrcpy.ffmpeg_path": "ffmpeg",
        "vision.profile_path": None,
    })
    info = main.capture_health(cfg, serial="device123")
    assert info["usable"] is False
    assert any("calibrated profile" in p for p in info["problems"])


def test_scrcpy_backend_without_a_device_serial_is_refused():
    cfg = _Config({
        "capture.backend": "scrcpy",
        "capture.scrcpy_path": "scrcpy",
        "capture.scrcpy.ffmpeg_path": "ffmpeg",
    })
    info = main.capture_health(cfg, serial=None)
    assert info["usable"] is False
    assert any("serial" in p for p in info["problems"])
