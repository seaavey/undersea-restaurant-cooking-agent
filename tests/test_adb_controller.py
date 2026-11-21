import pytest

from core.adb_controller import AdbController, AdbError, AdbTimeout, FakeRunner, parse_devices, parse_wm_size

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def test_parse_devices_list():
    out = (
        "List of devices attached\n"
        "R58M123ABC\tdevice product:beyond1 model:SM_G973F device:beyond1 transport_id:3\n"
        "emulator-5554\tunauthorized\n"
        "\n"
    )
    devs = parse_devices(out)
    assert len(devs) == 2
    assert devs[0].serial == "R58M123ABC"
    assert devs[0].model == "SM_G973F"
    assert devs[0].ready
    assert not devs[1].ready


def test_parse_wm_size_prefers_override():
    out = "Physical size: 1080x2400\nOverride size: 720x1600\n"
    assert parse_wm_size(out) == (720, 1600)


def test_parse_wm_size_physical_only():
    assert parse_wm_size("Physical size: 1080x2400\n") == (1080, 2400)
    assert parse_wm_size("nonsense") is None


def test_screencap_returns_png():
    runner = FakeRunner(png=PNG)
    ctrl = AdbController(runner=runner)
    assert ctrl.screencap_png() == PNG
    assert any("screencap" in " ".join(c) for c in runner.calls)


def test_screencap_rejects_non_png():
    ctrl = AdbController(runner=FakeRunner(png=b"garbage"))
    with pytest.raises(AdbError):
        ctrl.screencap_png()


def test_tap_uses_serial_and_coords():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.tap(123, 456)
    assert res.ok
    assert runner.calls[-1] == ["-s", "R58M", "shell", "input", "tap", "123", "456"]


def test_swipe_command_shape():
    runner = FakeRunner()
    ctrl = AdbController(serial="x", runner=runner)
    ctrl.swipe(1, 2, 3, 4, 250)
    assert runner.calls[-1][-6:] == ["swipe", "1", "2", "3", "4", "250"]


def test_dry_run_does_not_touch_adb():
    runner = FakeRunner()
    ctrl = AdbController(serial="x", runner=runner, dry_run=True)
    ctrl.tap(10, 10)
    assert runner.calls == []
    assert ctrl.action_history[-1].stdout == "dry-run"


def test_retry_on_failure_then_success():
    class Flaky:
        def __init__(self):
            self.n = 0

        def run(self, args, timeout=10.0, binary=False):
            self.n += 1
            if self.n == 1:
                raise AdbError("temporary")
            return 0, PNG

    ctrl = AdbController(serial="x", runner=Flaky(), retries=1, retry_delay=0.0)
    assert ctrl.screencap_png() == PNG


def test_timeout_is_not_retried_forever():
    class Slow:
        def __init__(self):
            self.n = 0

        def run(self, args, timeout=10.0, binary=False):
            self.n += 1
            raise AdbTimeout("slow")

    runner = Slow()
    ctrl = AdbController(serial="x", runner=runner, retries=3, retry_delay=0.0)
    with pytest.raises(AdbTimeout):
        ctrl.screencap_png()
    assert runner.n == 1


def test_multiple_devices_requires_serial():
    out = "List of devices attached\na\tdevice\nb\tdevice\n"
    ctrl = AdbController(runner=FakeRunner(devices_output=out))
    with pytest.raises(AdbError):
        _ = ctrl.serial


def test_screen_size_parsed_from_fake_shell():
    runner = FakeRunner(responses={"wm size": b"Physical size: 720x1600\n"})
    ctrl = AdbController(serial="x", runner=runner)
    assert ctrl.screen_size() == (720, 1600)
