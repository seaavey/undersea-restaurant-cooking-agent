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


def test_tap_sequence_batches_single_adb_shell_command():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.tap_sequence([(100, 200), (100, 200), (300, 400)], delay_s=0.12)
    assert res.ok
    assert len(runner.calls) == 1
    assert runner.calls[-1] == [
        "-s", "R58M", "shell",
        "input tap 100 200; sleep 0.120; input tap 100 200; sleep 0.120; input tap 300 400",
    ]


def test_tap_sequence_single_point_uses_single_tap():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.tap_sequence([(123, 456)], delay_s=0.12)
    assert res.ok
    assert runner.calls[-1] == ["-s", "R58M", "shell", "input", "tap", "123", "456"]


def test_tap_sequence_dry_run_does_not_touch_adb():
    runner = FakeRunner()
    ctrl = AdbController(serial="x", runner=runner, dry_run=True)
    res = ctrl.tap_sequence([(10, 20), (30, 40)], delay_s=0.12)
    assert res.ok
    assert runner.calls == []
    assert ctrl.action_history[-1].stdout == "dry-run"
    assert "sleep 0.120" in res.command[-1]


def test_tap_sequence_rejects_empty_points():
    ctrl = AdbController(serial="x", runner=FakeRunner(), dry_run=True)
    with pytest.raises(ValueError):
        ctrl.tap_sequence([])


def test_tap_sequence_uses_wider_delay_only_between_same_button_taps():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.tap_sequence(
        [(280, 310), (280, 310), (682, 388), (682, 464)],
        delay_s=0.16,
        same_point_delay_s=0.28,
    )
    assert res.ok
    assert runner.calls[-1] == [
        "-s", "R58M", "shell",
        "input tap 280 310; sleep 0.280; input tap 280 310; sleep 0.160; "
        "input tap 682 388; sleep 0.160; input tap 682 464",
    ]


def test_drag_and_tap_sequence_batches_swipe_and_recreate_taps_in_one_shell_call():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.drag_and_tap_sequence(
        754, 559, 601, 241,
        duration_ms=280,
        taps=[(682, 388), (682, 464), (805, 385)],
        post_drag_delay_s=0.08,
        delay_s=0.12,
        same_point_delay_s=0.28,
    )
    assert res.ok
    assert len(runner.calls) == 1
    assert runner.calls[-1] == [
        "-s", "R58M", "shell",
        "input swipe 754 559 601 241 280; sleep 0.080; "
        "input tap 682 388; sleep 0.120; input tap 682 464; sleep 0.120; input tap 805 385",
    ]
    res_empty = ctrl.drag_and_tap_sequence(10, 20, 30, 40, duration_ms=250, taps=[])
    assert res_empty.ok
    assert runner.calls[-1] == ["-s", "R58M", "shell", "input", "swipe", "10", "20", "30", "40", "250"]
    dry = AdbController(serial="x", runner=FakeRunner(), dry_run=True)
    res_dry = dry.drag_and_tap_sequence(1, 2, 3, 4, taps=[(5, 6), (5, 6)], delay_s=0.12, same_point_delay_s=0.28)
    assert res_dry.ok and res_dry.stdout == "dry-run"
    assert "sleep 0.280" in res_dry.command[-1]


def test_drag_sequence_batches_every_swipe_in_one_shell_call():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.drag_sequence([(1115, 570, 601, 241), (256, 367, 721, 241)], duration_ms=280,
                             delay_s=0.15)
    assert res.ok
    assert len(runner.calls) == 1
    assert runner.calls[-1] == [
        "-s", "R58M", "shell",
        "input swipe 1115 570 601 241 280; sleep 0.150; input swipe 256 367 721 241 280",
    ]


def test_drag_sequence_single_move_uses_single_swipe():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.drag_sequence([(10, 20, 30, 40)], duration_ms=250, delay_s=0.15)
    assert res.ok
    assert runner.calls[-1] == ["-s", "R58M", "shell", "input", "swipe", "10", "20", "30", "40", "250"]


def test_drag_sequence_rejects_empty_moves():
    ctrl = AdbController(serial="x", runner=FakeRunner(), dry_run=True)
    with pytest.raises(ValueError):
        ctrl.drag_sequence([])


def test_screencap_raw_bgr_parses_16_byte_and_12_byte_android_headers_and_rejects_png():
    import struct
    import numpy as np

    w, h = 4, 2
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[0, 0] = [10, 20, 30, 255]  # R=10, G=20, B=30 -> BGR [30, 20, 10]
    rgba[1, 3] = [200, 150, 100, 255]

    payload_16 = struct.pack("<IIII", w, h, 1, 1) + rgba.tobytes()
    ctrl16 = AdbController(serial="x", runner=FakeRunner(responses={"exec-out screencap": payload_16}))
    bgr16 = ctrl16.screencap_raw_bgr()
    assert bgr16.shape == (h, w, 3)
    assert tuple(int(v) for v in bgr16[0, 0]) == (30, 20, 10)
    assert tuple(int(v) for v in bgr16[1, 3]) == (100, 150, 200)

    payload_12 = struct.pack("<III", w, h, 1) + rgba.tobytes()
    ctrl12 = AdbController(serial="x", runner=FakeRunner(responses={"exec-out screencap": payload_12}))
    bgr12 = ctrl12.screencap_raw_bgr()
    assert bgr12.shape == (h, w, 3)
    assert tuple(int(v) for v in bgr12[0, 0]) == (30, 20, 10)

    ctrl_png = AdbController(serial="x", runner=FakeRunner(responses={"exec-out screencap": PNG}))
    with pytest.raises(AdbError):
        ctrl_png.screencap_raw_bgr()


def test_drag_and_tap_batch_interleaves_each_serve_with_its_recreate():
    """One shell call: drag, recreate, drag, recreate — in that order."""
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.drag_and_tap_batch(
        [((1115, 570, 601, 241), [(1305, 565)]),
         ((256, 367, 721, 241), [(280, 310)])],
        duration_ms=280, delay_s=0.15, post_drag_delay_s=0.08,
    )

    assert res.ok
    assert len(runner.calls) == 1
    script = runner.calls[-1][-1]
    assert script == (
        "input swipe 1115 570 601 241 280; sleep 0.080; input tap 1305 565"
        "; sleep 0.150; input swipe 256 367 721 241 280; sleep 0.080; input tap 280 310"
    ), script


def test_drag_and_tap_batch_with_one_entry_routes_to_the_single_pair_call():
    runner = FakeRunner()
    ctrl = AdbController(serial="R58M", runner=runner)
    res = ctrl.drag_and_tap_batch([((10, 20, 30, 40), [(50, 60)])], duration_ms=200)

    assert res.ok
    assert len(runner.calls) == 1
    script = runner.calls[-1][-1]
    assert script.startswith("input swipe 10 20 30 40 200")
    assert "input tap 50 60" in script


def test_drag_and_tap_batch_rejects_an_empty_batch():
    ctrl = AdbController(serial="x", runner=FakeRunner(), dry_run=True)
    with pytest.raises(ValueError):
        ctrl.drag_and_tap_batch([])


# --------------------------------------------------- bounded command history
def _tap_only_runner():
    """FakeRunner variant whose stdout is a realistic 4 KiB payload."""
    runner = FakeRunner(responses={"input tap": b"x" * 4096})
    return runner


def test_command_history_is_bounded():
    """A long session must not retain one ActionResult (with stdout) per command.

    Each entry carries its decoded stdout, measured at 4.3 kB for a 4 KiB
    payload, so an unbounded list is a real per-command cost, not a rounding
    error.
    """
    ctl = AdbController(runner=_tap_only_runner(), max_history=10)
    for i in range(250):
        ctl.tap(100 + i, 200)
    history = ctl.action_history
    assert len(history) == 10, f"history grew to {len(history)}"
    # The newest commands are the ones kept: history exists to debug the present
    # failure, not to audit a whole session. `command` is [... "tap", x, y].
    assert history[-1].command[-2] == "349"
    assert isinstance(history, list), "action_history must stay a list (public API)"


def test_command_history_default_bound_is_finite():
    ctl = AdbController(runner=_tap_only_runner())
    assert 0 < ctl._actions.maxlen <= 2000
    ctl.tap(1, 2)
    assert len(ctl.action_history) == 1
