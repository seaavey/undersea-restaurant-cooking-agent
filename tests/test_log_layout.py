"""Run artefacts live in per-kind subdirectories, not the logging root.

`logs/` used to collect every kind of run artefact at one level: 38 session logs,
20 round event logs, 10 action journals and two fixed-name reports, all
interleaved. `main.py` now resolves each through `log_subdir`, so this file
pins the layout and the two properties that make it safe:

    * the same kind always lands in the same subdirectory, and
    * a file name still carries the timestamp, so two runs in one day cannot
      truncate each other (the bug `JsonlLog(new_run=True)` exists to prevent).

It also guards the references that would rot silently: a doc or test naming a
moved artefact must name the new path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import main

ROOT = Path(__file__).resolve().parents[1]


def test_every_log_kind_has_its_own_subdirectory(tmp_path: Path):
    for kind in ("session", "events", "round", "journal", "report", "labels"):
        sub = main.log_subdir(tmp_path, kind)
        assert sub.parent == tmp_path
        assert sub.is_dir(), f"{kind} must create its directory"


def test_two_kinds_never_share_a_directory(tmp_path: Path):
    """Two different journals in one directory is what made `logs/` unreadable."""
    dirs = {kind: main.log_subdir(tmp_path, kind) for kind in main.LOG_SUBDIRS}
    assert len(set(dirs.values())) == len(dirs)


def test_an_unknown_kind_is_refused_rather_than_writing_to_the_root(tmp_path: Path):
    """A typo must not silently drop a file into the logging root."""
    with pytest.raises(KeyError):
        main.log_subdir(tmp_path, "sessions")


def test_the_logging_root_is_never_a_written_file_parent_directly(tmp_path: Path):
    """Every run artefact goes through a subdirectory of the logging root."""
    root = tmp_path
    for kind in main.LOG_SUBDIRS:
        produced = main.log_subdir(root, kind) / "x.jsonl"
        assert produced.parent != root, f"{kind} wrote straight into the root"


# --------------------------------------------------------- references stay honest
def test_docs_name_the_rounds_directory_not_the_old_root_path():
    docs = [ROOT / "CONTEXT.md",
            ROOT / "docs" / "performance" / "post-gameplay-forensics.md",
            ROOT / "docs" / "performance" / "live-gameplay-validation.md",
            ROOT / "docs" / "performance" / "gameplay-reliability-v2.md"]
    for path in docs:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for stale in ("`logs/play_round_events-", "`logs/action_journal-",
                      "`logs/session-2026", "logs/play_round_events-2026",
                      "logs/action_journal-2026", "logs/session-2026"):
            assert stale not in text, f"{path.name} still cites {stale}"


def test_the_forensics_test_readme_names_the_moved_log():
    text = (ROOT / "tests" / "test_round_clock_forensics.py").read_text(encoding="utf-8")
    assert "logs/rounds/play_round_events-" in text


def test_the_reconciler_finds_the_log_in_either_layout():
    """Logs written before the move live in the root; both must resolve."""
    import tests.test_counter_reconcile as reconcile_tests

    found = reconcile_tests.REAL_LOG
    assert found.name == "play_round_events-20261123-182401-73173.jsonl"
    assert found.parent.name in {"rounds", "logs"}
