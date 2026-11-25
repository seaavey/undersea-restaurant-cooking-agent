"""ADB transport: device enumeration, screenshot, tap, swipe, retries.

Only uses user-space ADB (no root, no file modification on device, no
memory injection, no network manipulation). Every mutating call returns an
ActionReport so the executor can verify the screen actually changed.
"""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable, Protocol


class AdbError(RuntimeError):
    pass


class AdbTimeout(AdbError):
    pass


@dataclass
class DeviceInfo:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    transport_id: str = ""
    raw: str = ""

    @property
    def ready(self) -> bool:
        return self.state == "device"


@dataclass
class ActionResult:
    ok: bool
    command: list[str]
    duration: float
    stdout: str = ""
    stderr: str = ""
    attempts: int = 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "command": self.command,
            "duration": round(self.duration, 3),
            "attempts": self.attempts,
            "stdout": self.stdout[:400],
            "stderr": self.stderr[:400],
        }


class AdbRunner(Protocol):
    """Anything able to run an adb argv. Lets tests swap in a fake."""

    def run(self, args: list[str], timeout: float = 10.0, binary: bool = False) -> tuple[int, bytes]:
        ...


class SubprocessAdbRunner:
    def __init__(self, adb_path: str = "adb"):
        self.adb_path = adb_path or "adb"

    def _binary(self) -> str:
        resolved = shutil.which(self.adb_path)
        if not resolved:
            raise AdbError(f"adb binary not found: {self.adb_path}")
        return resolved

    def run(self, args: list[str], timeout: float = 10.0, binary: bool = False) -> tuple[int, bytes]:
        cmd = [self._binary(), *args]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdbTimeout(f"adb timed out after {timeout}s: {' '.join(cmd)}") from exc
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", "replace").strip()
            raise AdbError(f"adb failed ({proc.returncode}): {' '.join(cmd)} :: {stderr}")
        return proc.returncode, proc.stdout


def parse_devices(output: str) -> list[DeviceInfo]:
    devices: list[DeviceInfo] = []
    lines = output.splitlines()
    for line in lines[1:]:
        line = line.strip()
        if not line or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = product = transport = ""
        for chunk in parts[2:]:
            if chunk.startswith("model:"):
                model = chunk.split(":", 1)[1]
            elif chunk.startswith("product:"):
                product = chunk.split(":", 1)[1]
            elif chunk.startswith("transport_id:"):
                transport = chunk.split(":", 1)[1]
        devices.append(
            DeviceInfo(
                serial=serial,
                state=state,
                model=model,
                product=product,
                transport_id=transport,
                raw=line,
            )
        )
    return devices


_SCREEN_SIZE_RE = re.compile(r"(?:Override|Physical)\s+size:\s*(\d+)x(\d+)")


def parse_wm_size(output: str) -> tuple[int, int] | None:
    matches = _SCREEN_SIZE_RE.findall(output)
    if not matches:
        return None
    # wm size prints Physical then Override; Override wins when present.
    w, h = matches[-1]
    return int(w), int(h)


class AdbController:
    def __init__(
        self,
        serial: str | None = None,
        adb_path: str = "adb",
        runner: AdbRunner | None = None,
        retries: int = 2,
        retry_delay: float = 0.35,
        timeout: float = 12.0,
        dry_run: bool = False,
        max_history: int = 500,
    ):
        self.runner = runner or SubprocessAdbRunner(adb_path)
        self.adb_path = adb_path
        self.retries = max(0, int(retries))
        self.retry_delay = retry_delay
        self.timeout = timeout
        self.dry_run = dry_run
        self._serial = serial
        #: Bounded audit trail of dispatched commands. It used to be an unbounded
        #: list: a long unattended session appended one ActionResult per command
        #: (each carrying its decoded stdout) and nothing ever released them.
        #: History is a debugging convenience, not evidence, so the newest
        #: `max_history` entries are kept and the oldest are dropped.
        self._actions: deque[ActionResult] = deque(maxlen=max(1, int(max_history)))

    # ---------------------------------------------------------------- device
    @property
    def serial(self) -> str:
        if self._serial:
            return self._serial
        devices = [d for d in self.devices() if d.ready]
        if not devices:
            raise AdbError("no ADB device in 'device' state; connect phone and enable USB debugging")
        if len(devices) > 1:
            raise AdbError(
                "multiple devices connected, set device.serial: "
                + ", ".join(d.serial for d in devices)
            )
        self._serial = devices[0].serial
        return self._serial

    def set_serial(self, serial: str | None) -> None:
        self._serial = serial

    def _args(self, *rest: str) -> list[str]:
        return ["-s", self.serial, *rest]

    def devices(self) -> list[DeviceInfo]:
        _, out = self.runner.run(["devices", "-l"], timeout=self.timeout)
        return parse_devices(out.decode("utf-8", "replace"))

    def wait_for_device(self, timeout: float = 20.0, poll: float = 0.5) -> DeviceInfo:
        deadline = time.monotonic() + timeout
        last: list[DeviceInfo] = []
        while time.monotonic() < deadline:
            try:
                last = self.devices()
            except AdbError:
                last = []
            for dev in last:
                if dev.ready and (self._serial is None or dev.serial == self._serial):
                    self._serial = dev.serial
                    return dev
            time.sleep(poll)
        raise AdbTimeout(f"device not ready after {timeout}s (seen: {[d.raw for d in last]})")

    def shell(self, *command: str, timeout: float | None = None) -> str:
        _, out = self._call(self._args("shell", *command), timeout=timeout or self.timeout)
        return out.decode("utf-8", "replace")

    def screen_size(self) -> tuple[int, int]:
        out = self.shell("wm", "size")
        size = parse_wm_size(out)
        if not size:
            raise AdbError(f"could not parse 'wm size' output: {out!r}")
        return size

    def current_activity(self) -> str:
        out = self.shell("dumpsys", "activity", "activities")
        for line in out.splitlines():
            if "mResumedActivity" in line or "topResumedActivity" in line:
                return line.strip()
        return ""

    def refresh_rate_hint(self) -> float | None:
        out = self.shell("dumpsys", "display")
        m = re.search(r"fps=([\d.]+)", out)
        return float(m.group(1)) if m else None

    # ------------------------------------------------------------ primitives
    def _call(self, args: list[str], timeout: float | None = None) -> tuple[int, bytes]:
        attempts = self.retries + 1
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self.runner.run(args, timeout=timeout or self.timeout)
            except AdbTimeout:
                raise
            except AdbError as exc:
                last_exc = exc
                if attempt < attempts:
                    time.sleep(self.retry_delay * attempt)
        raise AdbError(str(last_exc))

    def screencap_png(self, timeout: float | None = None) -> bytes:
        _, out = self._call(self._args("exec-out", "screencap", "-p"), timeout=timeout or self.timeout)
        if len(out) < 8 or out[:8] != b"\x89PNG\r\n\x1a\n":
            raise AdbError(f"screencap returned non-PNG payload ({len(out)} bytes)")
        return out

    def screencap_raw_bgr(self, timeout: float | None = None):
        """Capture an uncompressed RGBA framebuffer via `screencap` and return a BGR ndarray."""
        import cv2
        import numpy as np

        _, raw = self._call(self._args("exec-out", "screencap"), timeout=timeout or self.timeout)
        if len(raw) < 16 or raw[:8] == b"\x89PNG\r\n\x1a\n":
            raise AdbError(f"screencap raw returned invalid payload ({len(raw)} bytes)")
        w, h, fmt = struct.unpack("<III", raw[:12])
        if w <= 0 or h <= 0 or fmt != 1:
            raise AdbError(f"unsupported raw screencap header: {w}x{h} fmt={fmt}")
        payload_len = w * h * 4
        if len(raw) == 16 + payload_len:
            hdr_len = 16
        elif len(raw) == 12 + payload_len:
            hdr_len = 12
        else:
            raise AdbError(f"raw screencap size mismatch: got {len(raw)} bytes for {w}x{h}")
        rgba = np.frombuffer(raw[hdr_len:], dtype=np.uint8).reshape((h, w, 4))
        return cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGR)

    def screencap_file(self, path: str, timeout: float | None = None) -> bytes:
        """Fallback for devices where `exec-out` mangles binary output."""
        remote = "/sdcard/_cooking_agent_cap.png"
        self.shell("screencap", "-p", remote, timeout=timeout)
        _, out = self._call(self._args("exec-out", "cat", remote), timeout=timeout)
        self.shell("rm", "-f", remote)
        if len(out) < 8 or out[:8] != b"\x89PNG\r\n\x1a\n":
            raise AdbError("screencap fallback returned non-PNG payload")
        return out

    # ---------------------------------------------------------------- actions
    def tap(self, x: int, y: int, duration_ms: int = 40) -> ActionResult:
        start = time.monotonic()
        cmd = self._args("shell", "input", "tap", str(int(x)), str(int(y)))
        if self.dry_run:
            result = ActionResult(ok=True, command=cmd, duration=0.0, stdout="dry-run")
        else:
            _, out = self._call(cmd)
            result = ActionResult(ok=True, command=cmd, duration=time.monotonic() - start,
                                  stdout=out.decode("utf-8", "replace"))
        self._actions.append(result)
        return result

    @staticmethod
    def _tap_script_parts(
        pts: list[tuple[int, int]],
        delay_s: float = 0.12,
        same_point_delay_s: float | None = None,
    ) -> tuple[list[str], float]:
        delay = max(0.0, float(delay_s))
        same_delay = max(delay, float(same_point_delay_s)) if same_point_delay_s is not None else delay
        parts: list[str] = [f"input tap {pts[0][0]} {pts[0][1]}"]
        total_sleep = 0.0
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            is_same = abs(x2 - x1) <= 30 and abs(y2 - y1) <= 30
            gap = same_delay if (same_point_delay_s is not None and is_same) else delay
            if gap > 0:
                parts.append(f"sleep {gap:.3f}")
                total_sleep += gap
            parts.append(f"input tap {x2} {y2}")
        return parts, total_sleep

    def tap_sequence(
        self,
        points: Iterable[tuple[int, int]],
        delay_s: float = 0.12,
        same_point_delay_s: float | None = None,
    ) -> ActionResult:
        """Send multiple sequential taps in a single `adb shell` invocation."""
        pts = [(int(x), int(y)) for x, y in points]
        if not pts:
            raise ValueError("tap_sequence requires at least one point")
        if len(pts) == 1:
            return self.tap(pts[0][0], pts[0][1])
        parts, total_sleep = self._tap_script_parts(pts, delay_s=delay_s, same_point_delay_s=same_point_delay_s)
        script = "; ".join(parts)
        start = time.monotonic()
        cmd = self._args("shell", script)
        if self.dry_run:
            result = ActionResult(ok=True, command=cmd, duration=0.0, stdout="dry-run")
        else:
            timeout = max(self.timeout, total_sleep + len(pts) * 0.5 + 4.0)
            _, out = self._call(cmd, timeout=timeout)
            result = ActionResult(ok=True, command=cmd, duration=time.monotonic() - start,
                                  stdout=out.decode("utf-8", "replace"))
        self._actions.append(result)
        return result

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 220) -> ActionResult:
        start = time.monotonic()
        cmd = self._args(
            "shell", "input", "swipe",
            str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(int(duration_ms)),
        )
        if self.dry_run:
            result = ActionResult(ok=True, command=cmd, duration=0.0, stdout="dry-run")
        else:
            _, out = self._call(cmd)
            result = ActionResult(ok=True, command=cmd, duration=time.monotonic() - start,
                                  stdout=out.decode("utf-8", "replace"))
        self._actions.append(result)
        return result

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 600) -> ActionResult:
        return self.swipe(x1, y1, x2, y2, duration_ms)

    def drag_sequence(
        self,
        moves: Iterable[tuple[int, int, int, int]],
        duration_ms: int = 280,
        delay_s: float = 0.15,
    ) -> ActionResult:
        """Send several sequential drags in a single `adb shell` invocation.

        Serving three customers used to cost three ADB round trips (~0.4 s of
        overhead each, measured on the 2026-11-23 round). The caller validates
        every source/target before this call; this method only paces the moves.
        """
        items = [(int(x1), int(y1), int(x2), int(y2)) for x1, y1, x2, y2 in moves]
        if not items:
            raise ValueError("drag_sequence requires at least one move")
        if len(items) == 1:
            x1, y1, x2, y2 = items[0]
            return self.drag(x1, y1, x2, y2, duration_ms)
        delay = max(0.0, float(delay_s))
        parts: list[str] = []
        total_sleep = 0.0
        for index, (x1, y1, x2, y2) in enumerate(items):
            if index and delay > 0:
                parts.append(f"sleep {delay:.3f}")
                total_sleep += delay
            parts.append(f"input swipe {x1} {y1} {x2} {y2} {int(duration_ms)}")
        script = "; ".join(parts)
        start = time.monotonic()
        cmd = self._args("shell", script)
        if self.dry_run:
            result = ActionResult(ok=True, command=cmd, duration=0.0, stdout="dry-run")
        else:
            timeout = max(self.timeout, len(items) * (int(duration_ms) / 1000.0 + delay) + 4.0)
            _, out = self._call(cmd, timeout=timeout)
            result = ActionResult(ok=True, command=cmd, duration=time.monotonic() - start,
                                  stdout=out.decode("utf-8", "replace"))
        self._actions.append(result)
        return result

    def drag_and_tap_batch(
        self,
        entries: Iterable[tuple[tuple[int, int, int, int], Iterable[tuple[int, int]]]],
        duration_ms: int = 280,
        delay_s: float = 0.15,
        post_drag_delay_s: float = 0.08,
        same_point_delay_s: float | None = None,
    ) -> ActionResult:
        """Serve several customers, recreating each dish right after its drag.

        The 2026-11-24 rounds served dish after dish without rebuilding any of
        them, so a counter ran dry and the kitchen had to start a fresh cook for
        a dish that had just left. Rebuilding immediately after the hand-over
        keeps each station stocked instead of waiting for it to be empty.

        One `adb shell` call for the whole burst: three serve+recreate pairs used
        to cost six round trips (~0.4 s each, measured on the 2026-11-23 round).
        The caller validates every drag point AND every recreate tap before this
        call; this method only paces the gestures.
        """
        pairs: list[tuple[tuple[int, int, int, int], list[tuple[int, int]]]] = [
            ((int(x1), int(y1), int(x2), int(y2)), [(int(x), int(y)) for x, y in taps])
            for (x1, y1, x2, y2), taps in entries
        ]
        if not pairs:
            raise ValueError("drag_and_tap_batch requires at least one entry")
        if len(pairs) == 1:
            (x1, y1, x2, y2), taps = pairs[0]
            return self.drag_and_tap_sequence(
                x1, y1, x2, y2, duration_ms=duration_ms, taps=taps,
                post_drag_delay_s=post_drag_delay_s, delay_s=delay_s,
                same_point_delay_s=same_point_delay_s,
            )

        gap = max(0.0, float(delay_s))
        post_delay = max(0.0, float(post_drag_delay_s))
        parts: list[str] = []
        total_sleep = 0.0
        for index, ((x1, y1, x2, y2), taps) in enumerate(pairs):
            if index and gap > 0:
                parts.append(f"sleep {gap:.3f}")
                total_sleep += gap
            parts.append(f"input swipe {x1} {y1} {x2} {y2} {int(duration_ms)}")
            if taps and post_delay > 0:
                parts.append(f"sleep {post_delay:.3f}")
                total_sleep += post_delay
            if taps:
                tap_parts, tap_sleep = self._tap_script_parts(
                    taps, delay_s=delay_s, same_point_delay_s=same_point_delay_s
                )
                parts.extend(tap_parts)
                total_sleep += tap_sleep
        script = "; ".join(parts)
        start = time.monotonic()
        cmd = self._args("shell", script)
        if self.dry_run:
            result = ActionResult(ok=True, command=cmd, duration=0.0, stdout="dry-run")
        else:
            moves = len(pairs)
            timeout = max(self.timeout,
                          moves * (int(duration_ms) / 1000.0 + post_delay + gap)
                          + total_sleep + 4.0)
            _, out = self._call(cmd, timeout=timeout)
            result = ActionResult(ok=True, command=cmd, duration=time.monotonic() - start,
                                  stdout=out.decode("utf-8", "replace"))
        self._actions.append(result)
        return result

    def drag_and_tap_sequence(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 280,
        taps: Iterable[tuple[int, int]] = (),
        post_drag_delay_s: float = 0.08,
        delay_s: float = 0.12,
        same_point_delay_s: float | None = None,
    ) -> ActionResult:
        """Drag to serve, then immediately recreate via sequential taps in one `adb shell` call."""
        pts = [(int(x), int(y)) for x, y in taps]
        if not pts:
            return self.drag(x1, y1, x2, y2, duration_ms)
        parts: list[str] = [
            f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}"
        ]
        post_delay = max(0.0, float(post_drag_delay_s))
        total_sleep = post_delay
        if post_delay > 0:
            parts.append(f"sleep {post_delay:.3f}")
        tap_parts, tap_sleep = self._tap_script_parts(
            pts, delay_s=delay_s, same_point_delay_s=same_point_delay_s
        )
        parts.extend(tap_parts)
        total_sleep += tap_sleep
        script = "; ".join(parts)
        start = time.monotonic()
        cmd = self._args("shell", script)
        if self.dry_run:
            result = ActionResult(ok=True, command=cmd, duration=0.0, stdout="dry-run")
        else:
            timeout = max(self.timeout, int(duration_ms) / 1000.0 + total_sleep + len(pts) * 0.5 + 4.0)
            _, out = self._call(cmd, timeout=timeout)
            result = ActionResult(ok=True, command=cmd, duration=time.monotonic() - start,
                                  stdout=out.decode("utf-8", "replace"))
        self._actions.append(result)
        return result

    def keyevent(self, key: str) -> ActionResult:
        cmd = self._args("shell", "input", "keyevent", key)
        start = time.monotonic()
        if self.dry_run:
            result = ActionResult(ok=True, command=cmd, duration=0.0, stdout="dry-run")
        else:
            _, out = self._call(cmd)
            result = ActionResult(ok=True, command=cmd, duration=time.monotonic() - start,
                                  stdout=out.decode("utf-8", "replace"))
        self._actions.append(result)
        return result

    # ------------------------------------------------------------------ misc
    @property
    def action_history(self) -> list[ActionResult]:
        return list(self._actions)

    def rotate_to(self, orientation: str) -> None:
        """Best-effort: disable auto-rotate then set user rotation."""
        if orientation not in {"portrait", "landscape"}:
            return
        rotation = "0" if orientation == "portrait" else "1"
        try:
            self.shell("settings", "put", "system", "accelerometer_rotation", "0")
            self.shell("settings", "put", "system", "user_rotation", rotation)
        except AdbError:
            pass

    def push_templates(self, remote_dir: str, local_files: Iterable[str]) -> None:
        if self.dry_run:
            return
        self.shell("mkdir", "-p", remote_dir)
        for f in local_files:
            self._call(self._args("push", f, remote_dir))

    def ensure_binary(self) -> None:
        if shutil.which(self.adb_path) is None and not isinstance(self.runner, FakeRunner):
            raise AdbError(
                f"'{self.adb_path}' not on PATH. Arch: sudo pacman -S android-tools"
            )

    def env_summary(self) -> dict[str, Any]:
        return {
            "adb_path": self.adb_path,
            "serial": self._serial,
            "dry_run": self.dry_run,
            "ANDROID_HOME": os.environ.get("ANDROID_HOME", ""),
        }


class FakeRunner:
    """In-memory ADB used by tests and replay. Never touches a real device."""

    def __init__(self, devices_output: str = "List of devices attached\nemulator-5554\tdevice product:sdk model:Unit serial:0\n",
                 png: bytes = b"", responses: dict[str, bytes] | None = None):
        self.devices_output = devices_output
        self.png = png
        self.responses = responses or {}
        self.calls: list[list[str]] = []

    def run(self, args: list[str], timeout: float = 10.0, binary: bool = False) -> tuple[int, bytes]:
        self.calls.append(list(args))
        joined = " ".join(args)
        for needle, payload in self.responses.items():
            if needle in joined:
                return 0, payload
        if "devices" in args:
            return 0, self.devices_output.encode()
        if "exec-out" in args and "screencap" in args:
            return 0, self.png
        return 0, b""
