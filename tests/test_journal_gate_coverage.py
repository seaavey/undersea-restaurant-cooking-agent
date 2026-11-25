"""Every command that can dispatch a gesture must pass the journal gate.

The journal gate was first wired into `cmd_play` only. `cmd_run --live --yes` also
constructs an `ActionExecutor` and sends real taps, so it could start a session with
an unreconciled `TAP_MULAI` on disk — an irreversible ticketed gesture that may
already have reached the game, with nothing asking about it. That is precisely the
failure the journal exists to prevent, so the guard belongs on the *capability*
(dispatch), not on one command's name.

These tests pin the wiring two ways:

1. structurally — every `ActionExecutor(` construction in `main.py` sits inside a
   function that calls `_journal_gate`, so a new entry point fails here instead of
   silently shipping without the gate;
2. behaviourally — `cmd_run` and `cmd_play` both exit 3 on a blocking journal, and
   both continue on a clean one.

They read the real `main.py` rather than a copy, so the structural check cannot drift.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from core.action_journal import ActionJournal
from core.config import load_config

MAIN = Path(__file__).resolve().parents[1] / "main.py"


def _functions_constructing_an_executor() -> dict[str, ast.AST]:
    """Function name -> node, for every function that builds an ActionExecutor."""
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    out: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
                    and inner.func.id == "ActionExecutor"):
                out[node.name] = node
    return out


def _calls_journal_gate(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "_journal_gate"
        for n in ast.walk(node)
    )


def _classes_of_function(function_name: str) -> set[str]:
    """Enclosing class names for a method, or empty for a module-level function."""
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for inner in node.body:
                if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and inner.name == function_name:
                    out.add(node.name)
    return out


def _instantiation_sites(class_name: str) -> set[str]:
    """Functions that construct `class_name(...)`."""
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
                    and inner.func.id == class_name):
                out.add(node.name)
    return out


def _is_gated(function_name: str, node: ast.AST) -> bool:
    """True when this function, or every function that instantiates its class, gates.

    `Runner.build()` builds the executor; it is only reachable via `Runner(...)`,
    which `cmd_run` does after gating. Following that edge keeps the check honest
    instead of requiring the gate to be duplicated at the construction site.
    """
    if _calls_journal_gate(node):
        return True
    classes = _classes_of_function(function_name)
    if not classes:
        return False
    for cls in classes:
        sites = _instantiation_sites(cls)
        if not sites:
            return False
        tree = ast.parse(MAIN.read_text(encoding="utf-8"))
        for site in sites:
            site_node = next((n for n in ast.walk(tree)
                              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                              and n.name == site), None)
            if site_node is None or not _calls_journal_gate(site_node):
                return False
    return True


# ------------------------------------------------------------- structural
def test_the_scan_finds_the_functions_it_claims_to():
    """Guard against the structural test silently matching nothing."""
    builders = _functions_constructing_an_executor()
    assert "build" in builders, (
        "Runner.build no longer constructs an ActionExecutor (or was renamed); update "
        "this test rather than deleting it, or the gate requirement stops being checked"
    )
    assert "cmd_play" in builders
    # Runner.build must still be reachable from the gated command.
    assert _instantiation_sites("Runner") == {"cmd_run"}, (
        "Runner is no longer constructed only from cmd_run; the gate analysis below "
        f"assumes that edge. Sites found: {sorted(_instantiation_sites('Runner'))}"
    )


def test_every_executor_construction_is_behind_the_gate():
    unguarded = sorted(name for name, node in _functions_constructing_an_executor().items()
                       if not _is_gated(name, node))
    assert not unguarded, (
        "these functions can dispatch gestures without a gated caller: "
        f"{unguarded}. An unresolved irreversible action may already have reached the "
        "game, so a live start here could spend a second ticket."
    )


def test_the_gate_is_a_single_shared_implementation():
    """Two copies would drift; `cmd_play` originally had the only copy."""
    source = MAIN.read_text(encoding="utf-8")
    assert source.count("def _journal_gate") == 1
    # scan_journals must not be called directly from a command any more.
    direct = [m for m in re.finditer(r"\bscan_journals\(", source)]
    assert len(direct) == 2, (
        "scan_journals should appear once in its import and once inside "
        f"_journal_gate; found {len(direct)} call sites"
    )


# ------------------------------------------------------------- behavioural
@pytest.fixture()
def config_blocked(tmp_path):
    """A config whose journal directory holds an unresolved irreversible intent."""
    journal_dir = tmp_path / "logs" / "journals"
    journal_dir.mkdir(parents=True)
    j = ActionJournal(journal_dir / "action_journal-earlier-1111.jsonl")
    j.note_intent("mulai#1", "TAP_MULAI", point=(1300, 650))
    j.close()
    return load_config(None).with_overrides({
        "logging": {"dir": str(tmp_path / "logs")},
        "runtime": {"dry_run": True},
    })


@pytest.fixture()
def config_clean(tmp_path):
    (tmp_path / "logs" / "journals").mkdir(parents=True)
    return load_config(None).with_overrides({
        "logging": {"dir": str(tmp_path / "logs")},
        "runtime": {"dry_run": True},
    })


def test_the_gate_allows_a_clean_journal(config_clean):
    import main

    assert main._journal_gate(config_clean, dry_run=True) is None
    assert main._journal_gate(config_clean, dry_run=False) is None


def test_the_gate_blocks_a_live_start_on_an_unreconciled_tap(config_blocked):
    import main

    assert main._journal_gate(config_blocked, dry_run=False) == 3


def test_the_gate_lets_a_dry_run_through_but_says_so(config_blocked, capsys):
    import main

    assert main._journal_gate(config_blocked, dry_run=True) is None
    out = capsys.readouterr().out
    assert "IRREVERSIBLE" in out
    assert "dry run: continuing" in out


def test_cmd_run_refuses_a_live_start_before_dispatching(config_blocked, monkeypatch):
    """The regression: cmd_run used to spend a ticket here."""
    import main

    dispatched = []
    monkeypatch.setattr(main, "Runner",
                        lambda *a, **k: dispatched.append("runner created"))
    args = type("A", (), {"live": True, "yes": True, "serial": None})()
    code = main.cmd_run(config_blocked, args, logger=None)

    assert code == 3, "cmd_run must refuse a live start with an unreconciled tap"
    assert dispatched == [], "no runner may be created when the gate blocks"


def test_cmd_play_refuses_a_live_start_before_navigating(config_blocked, monkeypatch):
    import main

    built = []
    monkeypatch.setattr(main, "AdbController",
                        lambda *a, **k: built.append("controller"))
    args = type("A", (), {"live": True, "yes": True, "dry_run": False,
                          "no_jev": True, "serial": None})()
    code = main.cmd_play(config_blocked, args, logger=None)

    assert code == 3
    assert built == [], "no controller may be constructed when the gate blocks"


def test_a_dry_run_still_proceeds_on_a_blocked_journal(config_blocked):
    """A dry run dispatches nothing, so refusing it would only hide the state."""
    import main

    assert main._journal_gate(config_blocked, dry_run=True) is None
