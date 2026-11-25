"""`play` must be able to start a round, and only with explicit authorisation.

`cmd_play` navigates and orchestrates rounds, but nothing in it ever set
`navigator.allow_ticket_spend`, and `--tap-mulai` was registered only on the `navigate`
subparser. So `main.py play --tap-mulai` was an argparse error, and `play --live` could
navigate to the minigame but could never start a round — the one thing the command exists
to do.

The authorisation model stays strict:

  * `--tap-mulai` is a separate flag from `--live`: going live does not imply spending;
  * a dry run never spends, even with the flag, because a dry run dispatches nothing and
    claiming otherwise would be a lie in the logs;
  * the resolved state is logged, so a run's own artifacts say whether spending was
    authorised rather than leaving it to be inferred.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

MAIN = Path(__file__).resolve().parents[1] / "main.py"


def _play_parser_source() -> str:
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "build_parser":
            return ast.get_source_segment(src, node) or ""
    raise AssertionError("build_parser not found")


def test_play_accepts_tap_mulai():
    """The CLI must be able to express the one authorised ticket spend."""
    body = _play_parser_source()
    # The flag is added on the `pl` (play) subparser.
    assert 'pl.add_argument("--tap-mulai"' in body, (
        "play --tap-mulai was an argparse error; the flag existed only on navigate"
    )


def test_play_threads_the_flag_into_the_navigator():
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "cmd_play":
            body = ast.get_source_segment(src, node) or ""
            break
    else:
        raise AssertionError("cmd_play not found")
    assert "nav.allow_ticket_spend" in body, (
        "cmd_play builds a navigator; without this it can never tap Mulai"
    )
    assert 'getattr(args, "tap_mulai", False)' in body, (
        "read the flag defensively so a caller without it still works"
    )


def test_a_dry_run_never_authorises_spending():
    """A dry run dispatches nothing, so claiming spend authority would be false."""
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    body = ""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "cmd_play":
            body = ast.get_source_segment(src, node) or ""
            break
    assert "and not dry_run" in body, (
        "the authorisation must be gated on a real run, not just on the flag"
    )


def test_the_resolved_authorisation_is_logged():
    """A run's artifacts should say whether spending was allowed."""
    src = MAIN.read_text(encoding="utf-8")
    assert "ticket spend AUTHORISED" in src
    assert "ticket spend NOT authorised" in src


def test_the_navigator_defaults_to_no_spending():
    """The safe default must remain: a navigator without the flag cannot buy."""
    from core.game_navigator import build_navigator  # noqa: F401
    src = (Path(__file__).resolve().parents[1] / "core" / "game_navigator.py").read_text(
        encoding="utf-8")
    assert 'cfg.get("allow_ticket_spend", False)' in src, (
        "allow_ticket_spend must default to False"
    )
