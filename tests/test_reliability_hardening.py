import pytest

from core.action_journal import ActionJournal


def test_intent_without_dispatch_record_is_uncertain(tmp_path):
    journal = ActionJournal(tmp_path / "action_journal-crash.jsonl")
    journal.note_intent("id", "TAP_MULAI")
    assert journal.unresolved()[0]["outcome"] == "dispatch_unknown"


def test_malformed_records_are_counted_once_per_scan(tmp_path):
    journal = ActionJournal(tmp_path / "action_journal-crash.jsonl")
    journal.path.write_bytes(b'[]\n\xff')
    for _ in range(2):
        assert journal.records() == []
        assert journal.corrupt_lines == 2


@pytest.mark.parametrize("changed", [True, False])
def test_legacy_serve_visual_verdict_is_not_terminal(tmp_path, changed):
    journal = ActionJournal(tmp_path / "action_journal-old.jsonl")
    journal.note_intent("id", "SERVE_CUSTOMER")
    journal.note_dispatched("id", "SERVE_CUSTOMER", ok=True)
    journal.note_verified("id", "SERVE_CUSTOMER", verified=changed, changed=changed)
    assert len(journal.unresolved()) == 1


def test_restart_blocks_irreversible_input_until_observation(tmp_path):
    first = ActionJournal(tmp_path / "action_journal-first.jsonl")
    calls = []
    action_id = first.tap_irreversible("TAP_MULAI", lambda *p: calls.append(p), 1, 1)
    second = ActionJournal(tmp_path / "action_journal-second.jsonl")
    with pytest.raises(RuntimeError, match="recovery required"):
        second.tap_irreversible("TAP_MULAI", lambda *p: calls.append(p), 1, 1)
    assert len(calls) == 1
    assert first.reconcile(action_id, observed=True, reason="gameplay clock visible")["resolved"]
    assert second.recovery_blocker() is None


def test_failed_dispatch_blocks_restart(tmp_path):
    journal = ActionJournal(tmp_path / "action_journal-timeout.jsonl")

    def tap(*_):
        raise TimeoutError("ADB timeout")

    with pytest.raises(TimeoutError):
        journal.tap_irreversible("CONFIRM_ROUND_END", tap, 1, 1)
    assert [record["stage"] for record in journal.records()] == ["intent", "dispatch_uncertain"]
    assert journal.recovery_blocker()


def test_duplicate_semantic_events_are_idempotent(tmp_path):
    journal = ActionJournal(tmp_path / "action_journal-dupe.jsonl")
    journal.note_intent("id", "SERVE_CUSTOMER")
    journal.note_dispatched("id", "SERVE_CUSTOMER", ok=True)
    for _ in range(2):
        journal.note_semantic("id", "SERVE_CUSTOMER", "probable_success", "count decreased")
    assert journal.summary()["unresolved_by_outcome"] == {"probable_success": 1}
    assert journal.corrupt_lines == 0


@pytest.mark.parametrize("source", ["adb-png", "adb-raw", "scrcpy"])
def test_screenshot_is_decodable_and_cached(source):
    import numpy as np
    from core.screen_capture import decode_png, encode_png
    from core.types import FrameRecord

    pixels = np.full((4, 5, 3), 17, dtype=np.uint8)
    frame = FrameRecord(encode_png(pixels) if source == "adb-png" else b"",
                        0, 5, 4, source, bgr=None if source == "adb-png" else pixels)
    png = frame.as_png()
    assert png and frame.as_png() is png
    assert np.array_equal(decode_png(png), pixels)


@pytest.mark.parametrize("png", [b"", b"damaged"])
def test_invalid_frame_cannot_be_written_as_png(png):
    from core.types import FrameRecord

    with pytest.raises(ValueError):
        FrameRecord(png, 0).as_png()


def test_error_screenshot_uses_bgr_pixels(tmp_path):
    import logging
    from types import SimpleNamespace

    import numpy as np
    from core.screen_capture import decode_png
    from core.types import FrameRecord
    from main import Runner

    runner = SimpleNamespace(
        agent=SimpleNamespace(metrics={"failed_actions": 1}, state=None,
                              summary=lambda: {"metrics": {}, "transitions": []}),
        _stop_capture=lambda: None,
        jsonl=SimpleNamespace(write=lambda *_: None),
        recorder=None,
        config=SimpleNamespace(get=lambda *_: True, resolve_path=lambda *_: tmp_path),
        logger=logging.getLogger(__name__),
        last_frame=FrameRecord(b"", 0, 5, 4, "scrcpy", bgr=np.zeros((4, 5, 3), dtype=np.uint8)),
    )
    Runner._finish(runner)
    [path] = (tmp_path / "errors").glob("*.png")
    assert decode_png(path.read_bytes()).shape == (4, 5, 3)
