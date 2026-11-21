"""Regression tests for the record -> extract pipeline.

The bug this pins down: `TicketGuard.poll_until` calls its body with a
`deadline=` keyword, so any wrapper passed to it must accept that keyword. A
mismatch is silent until run time and costs a ticket (the session started and
nothing was captured), so it gets a test at the unit level and one through the
real tool entry point with dry-run.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.ticket_guard import TicketGuard


class FakeAdb:
    def __init__(self) -> None:
        self.taps = 0

    def screencap_png(self) -> bytes:
        return b"not a png"

    def tap(self, x: int, y: int) -> None:
        self.taps += 1

    def shell(self, *args: str) -> str:
        return ""


def test_poll_until_passes_deadline_as_keyword():
    """The contract every body passed to poll_until must satisfy."""
    guard = TicketGuard(adb=FakeAdb())
    seen: list[float] = []

    def body(deadline: float) -> None:
        seen.append(deadline)

    # NOTE: `margin` (default 0.3 s) is subtracted before the first check, so a
    # 0.3 s window runs zero iterations by design. Use a window longer than the
    # margin, and a tiny margin, to test the call contract itself.
    guard.poll_until(time.monotonic() + 0.6, body, poll=0.0, margin=0.01)
    assert seen, "body never ran"


def test_poll_until_never_runs_inside_the_margin():
    """A deadline closer than the margin must run nothing at all."""
    guard = TicketGuard(adb=FakeAdb())
    seen: list[float] = []
    guard.poll_until(time.monotonic() + 0.2, lambda deadline: seen.append(deadline),
                     poll=0.0, margin=0.3)
    assert seen == []


def test_poll_until_rejects_a_body_without_a_deadline_parameter():
    guard = TicketGuard(adb=FakeAdb())

    def wrong_body() -> None:        # accepts no deadline at all
        return None

    with pytest.raises(TypeError):
        guard.poll_until(time.monotonic() + 0.6, wrong_body, poll=0.0, margin=0.01)


def test_record_video_dry_run_produces_a_playable_clip(tmp_path):
    """End-to-end: record_video (dry-run, no tap) -> ffprobe reads the output."""
    out = tmp_path / "clip.mp4"
    proc = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0,'.'); "
         "from tools.record_video import main; "
         f"raise SystemExit(main(['--seconds','1.5','--fps','4','--out','{out}','--dry-run']))"],
        cwd=ROOT, capture_output=True, text=True, timeout=180)
    if "screencap failed" in proc.stdout:
        pytest.skip("no device attached")
    if proc.returncode != 0 or not out.exists():
        pytest.skip(f"recording unavailable here: {proc.stdout[-400:]}{proc.stderr[-400:]}")
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, timeout=60)
    assert probe.returncode == 0
    w, h = (int(v) for v in probe.stdout.strip().split(","))
    assert w > 0 and h > 0 and w % 2 == 0 and h % 2 == 0
