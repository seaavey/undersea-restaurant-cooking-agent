"""Tests for the calibrated 6-station KitchenDetector on real 1612x720 fixtures and demo frames."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from core.kitchen_detector import KitchenDetector

ROOT = Path(__file__).resolve().parents[1]
REF_REAL = ROOT / "assets" / "reference" / "real_session"
FIX_REAL = Path(__file__).resolve().parents[1] / "assets" / "fixtures" / "real"
DEMO_FRAMES = ROOT / "logs" / "videos" / "demo_frames"


def _det() -> KitchenDetector:
    return KitchenDetector(REF_REAL / "frame_kitchen_empty.png")


def _by_id(snap):
    return {s.id: s for s in snap.stations}


def test_empty_and_real_1612x720_frames_are_idle_in_kitchen():
    kd = _det()
    expected_ids = {"soda", "icecream", "fryer_chicken", "fryer_fries", "oven", "grill", "plateprep"}
    for path in (
        REF_REAL / "frame_kitchen_empty.png",
        REF_REAL / "frame_3_customers.png",
        FIX_REAL / "003.png",
        FIX_REAL / "004.png",
        FIX_REAL / "005.png",
        FIX_REAL / "006.png",
    ):
        assert path.exists(), f"missing fixture {path}"
        img = cv2.imread(str(path))
        snap = kd.detect(img)
        assert snap.in_kitchen is True, path.name
        assert snap.ready_items == [], path.name
        assert snap.ready_sources == {}, path.name
        by_id = _by_id(snap)
        assert set(by_id) == expected_ids
        assert all(s.state == "idle" for s in by_id.values()), {k: v.state for k, v in by_id.items()}


def test_lobby_and_dimmed_start_fail_closed():
    kd = _det()
    for path in (FIX_REAL / "lobby_01.png", REF_REAL / "frame_session_start.png"):
        assert path.exists(), f"missing fixture {path}"
        snap = kd.detect(cv2.imread(str(path)))
        assert snap.in_kitchen is False, path.name
        assert snap.stations == []
        assert snap.ready_items == []


def test_invalid_inputs_and_missing_baseline_fail_closed(tmp_path):
    kd = _det()
    assert kd.detect(np.zeros((720, 400, 3), dtype=np.uint8)).in_kitchen is False  # portrait
    assert kd.detect(np.zeros((100, 100), dtype=np.uint8)).in_kitchen is False     # grayscale
    missing = KitchenDetector(tmp_path / "nope.png")
    snap = missing.detect(cv2.imread(str(REF_REAL / "frame_kitchen_empty.png")))
    assert snap.in_kitchen is False


def test_kitchen_points_scale_with_caller_resolution():
    kd = _det()
    full = cv2.imread(str(REF_REAL / "frame_kitchen_empty.png"))
    half = cv2.resize(full, (806, 360))
    snap = kd.detect(half)
    assert snap.in_kitchen is True
    grill = _by_id(snap)["grill"]
    assert 600 <= grill.open_point.x <= 700
    assert grill.box.x2 <= 806 and grill.box.y2 <= 360


needs_demo = pytest.mark.skipif(
    not (DEMO_FRAMES / "seq_067.8.png").exists(),
    reason="local manual recording frames not present",
)


@needs_demo
def test_demo_non_gameplay_and_idle_frames():
    kd = _det()
    assert kd.detect(cv2.imread(str(DEMO_FRAMES / "proof_mulai_tap.png"))).in_kitchen is False
    assert kd.detect(cv2.imread(str(DEMO_FRAMES / "proof_round_end.png"))).in_kitchen is False
    idle = kd.detect(cv2.imread(str(DEMO_FRAMES / "proof_gameplay_idle.png")))
    assert idle.in_kitchen is True
    assert idle.ready_items == []
    assert all(s.state == "idle" for s in idle.stations)


@needs_demo
def test_demo_cooking_and_ready_progression():
    kd = _det()

    s44 = kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_044.8.png")))
    assert s44.in_kitchen is True
    assert len(s44.ready_sources.get("soda", [])) == 3
    assert len(s44.ready_sources.get("icecream", [])) == 2
    st44 = _by_id(s44)
    assert st44["fryer_chicken"].state == "busy"
    assert st44["fryer_fries"].state == "busy"
    assert st44["grill"].state == "busy"
    assert st44["plateprep"].state == "idle"

    s49 = kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_049.5.png")))
    assert "burger" in s49.ready_items
    st49 = _by_id(s49)
    assert st49["oven"].state == "idle"
    assert st49["oven"].job_eta == 0.25  # topped dough ready to bake

    s53 = kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_053.5.png")))
    assert _by_id(s53)["oven"].state == "busy"
    assert "burger" not in s53.ready_items

    s56 = kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_056.5.png")))
    assert "pizza" in s56.ready_items
    assert len(s56.ready_sources["pizza"]) == 2
    assert _by_id(s56)["oven"].state == "busy"

    s67 = kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_067.8.png")))
    assert set(s67.ready_items) == {"chicken", "fries", "icecream", "pizza", "soda"}
    assert "burger" not in s67.ready_items

    s108 = kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_108.0.png")))
    assert set(s108.ready_items) == {"burger", "fries", "icecream", "soda"}
    st108 = _by_id(s108)
    assert st108["fryer_chicken"].state == "ready"
    assert st108["fryer_fries"].state == "ready"
    assert st108["oven"].state == "busy"


def test_opening_empty_kitchen_emits_full_fill_tap_sequences():
    kd = _det()
    full = cv2.imread(str(REF_REAL / "frame_kitchen_empty.png"))
    snap = kd.detect(full)
    by_id = _by_id(snap)
    assert by_id["soda"].as_dict()["tap_sequence"] == [(280, 310)] * 3
    assert by_id["icecream"].as_dict()["tap_sequence"] == [(225, 450)] * 3
    assert by_id["fryer_chicken"].as_dict()["tap_sequence"] == [(412, 652)]
    assert by_id["fryer_fries"].as_dict()["tap_sequence"] == [(492, 658)]
    assert by_id["grill"].as_dict()["tap_sequence"] == [(1305, 565)] * 4
    assert by_id["plateprep"].as_dict()["tap_sequence"] == (
        [(1115, 570)] * 4 + [(1140, 390), (1140, 452)] * 4
    )
    assert by_id["oven"].as_dict()["tap_sequence"] == [
        (682, 388), (682, 464), (682, 388), (682, 464), (805, 385), (805, 462),
        (682, 388), (682, 464), (805, 385),
    ]

    half = cv2.resize(full, (806, 360))
    snap_half = kd.detect(half)
    for s in snap_half.stations:
        for p in s.tap_sequence:
            assert 0 <= p.x < 806 and 0 <= p.y < 360


@needs_demo
def test_demo_frames_emit_calibrated_partial_and_combo_tap_sequences():
    kd = _det()

    s44 = _by_id(kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_044.8.png"))))
    assert len(s44["icecream"].tap_sequence) == 1
    assert len(s44["plateprep"].tap_sequence) == 9
    assert s44["soda"].tap_sequence == []

    s49 = _by_id(kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_049.5.png"))))
    assert len(s49["oven"].tap_sequence) == 5
    # seq_049.5.png is 1600x720 (scaled by 1600/1612 from BASE_W): lift basket -> immediate raw reload
    assert s49["fryer_chicken"].as_dict()["tap_sequence"] == [(405, 550), (409, 652)]
    assert s49["fryer_fries"].as_dict()["tap_sequence"] == [(491, 550), (488, 658)]
    assert len(s49["grill"].tap_sequence) == 7

    s108 = _by_id(kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_108.0.png"))))
    assert len(s108["plateprep"].tap_sequence) == 6


def test_oven_onion_only_dough_is_not_treated_as_having_sausage():
    kd = _det()
    img = cv2.imread(str(REF_REAL / "frame_kitchen_empty.png")).copy()
    # Dough 0 box is (758, 354, 90, 54); paint ~560 red sauce-rim px + ~210 white onion px
    img[358:378, 762:790] = (20, 20, 230)
    img[380:395, 795:809] = (240, 240, 240)
    snap = kd.detect(img)
    d0 = snap.details["oven"]["doughs"][0]
    assert d0["has_onion"] is True
    assert d0["has_sausage"] is False
    assert d0["ready"] is False
    ov_seq = _by_id(snap)["oven"].as_dict()["tap_sequence"]
    assert ov_seq[0] in {(682, 388), (682, 464)}
    assert (805, 385) not in ov_seq[:2]


def test_recreate_sequences_match_calibrated_dishes_on_real_frames():
    kd = _det()
    empty = cv2.imread(str(REF_REAL / "frame_kitchen_empty.png"))
    snap = kd.detect(empty)
    rec = {k: [p.as_tuple() for p in pts] for k, pts in snap.recreate_sequences.items()}
    assert rec["soda"] == [(280, 310)]
    assert rec["icecream"] == [(225, 450)]
    assert rec["pizza"] == [(682, 388), (682, 464), (805, 385)]
    assert rec["burger"] == [(1115, 570), (1140, 390), (1140, 452), (1305, 565)]
    assert rec["chicken"] == [(412, 652)]
    assert rec["fries"] == [(492, 658)]


@needs_demo
def test_recreate_sequences_adapt_to_cooked_grates_topped_dough_and_occupied_fryers():
    kd = _det()
    # seq_049.5.png is 1600x720 with topped pizza doughs, cooked grill patties, and occupied fryers
    snap = kd.detect(cv2.imread(str(DEMO_FRAMES / "seq_049.5.png")))
    rec = {k: [p.as_tuple() for p in pts] for k, pts in snap.recreate_sequences.items()}
    assert len(rec["pizza"]) == 1  # topped dough loads in 1 tap
    assert rec["chicken"] == [(405, 550), (409, 652)]  # lift cooked chicken + reload raw
    assert rec["fries"] == [(491, 550), (488, 658)]    # lift cooked fries + reload raw
    assert len(rec["burger"]) == 5  # bun, lettuce, tomato, cooked grate center, reload grill
