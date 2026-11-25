"""`run --live` must actually be live, and a missing preview must not abort a round.

Two defects surfaced by the first authorised live attempt, before it touched the phone.

1. `cmd_run` computed `dry_run = config AND not args.live`, then branched on
   `if dry_run and args.live:` — a condition that can never hold, because `dry_run` is
   already False whenever `--live` was passed. So `main.py run --live` started a DRY
   session and logged `dry_run=True` while the operator believed it was live. It fails
   safe, but the flag lies: an operator would conclude the bot does not work when it had
   simply never tapped.

2. `_run_with_preview` called `cv2.namedWindow` unguarded. `opencv-python-headless` has
   no GUI backend and raises `cv2.error` there, so the run died at startup — a live
   session killed by a display detail, before any gesture.

Both are pinned here so the next attempt either works or says why.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.config import load_config

MAIN = Path(__file__).resolve().parents[1] / "main.py"


def _cmd_run_source() -> str:
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "cmd_run":
            return ast.get_source_segment(src, node) or ""
    raise AssertionError("cmd_run not found in main.py")


# ------------------------------------------------------- the lying flag
def test_the_dead_branch_is_gone():
    """`dry_run and args.live` can never be true; its presence was the bug."""
    body = _cmd_run_source()
    # Written with the comment stripped so the explanation of the old bug (which
    # quotes the condition) does not count as the bug still being present.
    code_only = "\n".join(ln for ln in body.splitlines()
                          if not ln.lstrip().startswith("#"))
    assert "if dry_run and args.live" not in code_only, (
        "that condition is unsatisfiable and made --live a no-op"
    )


def test_the_resolved_mode_is_written_into_the_config():
    body = _cmd_run_source()
    assert 'config.with_overrides({"runtime": {"dry_run": dry_run}})' in body, (
        "the Runner reads runtime.dry_run from config, so the resolved value must land "
        "there or --live silently has no effect"
    )


def test_live_flag_is_read_defensively():
    """`args` may come from a caller that lacks the attribute (the CLI builds it)."""
    body = _cmd_run_source()
    assert 'getattr(args, "live", False)' in body


# -------------------------------------------------- behavioural check
@pytest.fixture()
def blank_config(tmp_path):
    (tmp_path / "logs" / "journals").mkdir(parents=True)
    return load_config(None).with_overrides({
        "logging": {"dir": str(tmp_path / "logs")},
        "runtime": {"dry_run": True},
    })


def test_live_overrides_a_dry_config_end_to_end(blank_config, monkeypatch):
    """The bug's observable effect: config must end up non-dry when --live is given."""
    import main

    seen: dict = {}

    class FakeRunner:
        def __init__(self, config, args, logger, jsonl):
            seen["dry_run"] = config.get("runtime.dry_run")

        def run(self):
            return 0

    monkeypatch.setattr(main, "Runner", FakeRunner)
    monkeypatch.setattr(main, "JsonlLog", lambda *a, **k: type("L", (), {
        "write": lambda *a, **k: None, "close": lambda *a, **k: None})())
    args = type("A", (), {"live": True, "yes": True, "headless": True,
                          "record": False, "duration": 1, "serial": None})()
    main.cmd_run(blank_config, args, logger=None)
    assert seen["dry_run"] is False, (
        "run --live with runtime.dry_run: true in config must resolve to live"
    )


def test_no_live_keeps_dry(blank_config, monkeypatch):
    import main

    seen: dict = {}

    class FakeRunner:
        def __init__(self, config, args, logger, jsonl):
            seen["dry_run"] = config.get("runtime.dry_run")

        def run(self):
            return 0

    monkeypatch.setattr(main, "Runner", FakeRunner)
    monkeypatch.setattr(main, "JsonlLog", lambda *a, **k: type("L", (), {
        "write": lambda *a, **k: None, "close": lambda *a, **k: None})())
    args = type("A", (), {"live": False, "yes": True, "headless": True,
                          "record": False, "duration": 1, "serial": None})()
    main.cmd_run(blank_config, args, logger=None)
    assert seen["dry_run"] is True


# ------------------------------------------------------- preview fallback
def test_preview_falls_back_to_headless_when_gui_is_missing(monkeypatch):
    """A headless OpenCV must degrade, not abort a live session.

    `cv2` is imported inside the method, so the stub goes through `sys.modules`.
    """
    import sys
    import types

    import main

    called = {}

    fake_cv2 = types.ModuleType("cv2")

    class _Err(Exception):
        pass

    def _named_window(*a, **k):
        raise _Err("The function is not implemented. Rebuild the library")

    setattr(fake_cv2, "namedWindow", _named_window)
    setattr(fake_cv2, "error", _Err)
    setattr(fake_cv2, "WINDOW_NORMAL", 0)
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)

    class FakeRunner:
        def _run_headless(self, duration):
            called["headless"] = duration
            return 0

    runner = FakeRunner()
    result = main.Runner._run_with_preview(runner, 5.0)
    assert result == 0
    assert called["headless"] == 5.0


def test_the_preview_fallback_names_a_way_to_watch():
    """An operator told 'headless' needs to know how to see the round."""
    src = MAIN.read_text(encoding="utf-8")
    assert "scrcpy --no-audio" in src
