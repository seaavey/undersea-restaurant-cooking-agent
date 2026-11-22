"""Real-frame regression for the GameNavigator's screen signals.

Every asserted number was measured on saved frames of the itel P661N at
1612x720 before it was written down. The point of the test is the *separation*:
a screen class must clear its gate while every other class stays under it, so a
threshold cannot be loosened later to rescue one screen without failing here.

Frames used (all present in the repo, all 1612x720):
  * main lobby, no popup ......... logs/capture/navigator/t05_close4.png
  * main lobby behind a popup ... logs/capture/navigator/t04_wait.png
  * Undersea entry page .......... logs/capture/navigator/t07_now.png
  * gameplay (held out) .......... logs/recordings/rec-20261122-124750/frames/000020.png
  * Undersea entry page held out . logs/recordings/rec-20261122-124750/frames/000037.png

The gameplay template was cut from frame 000011 of that recording, and 000020 /
000037 are different frames, so the positives below are held out from the
template source rather than self-matched.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import pytest

from core.vision_engine import TemplateLibrary, VisionEngine

ROOT = Path(__file__).resolve().parents[1]
NAV = ROOT / "logs" / "capture" / "navigator"
REC = ROOT / "logs" / "recordings" / "rec-20261122-124750" / "frames"

FRAMES = {
    "lobby_clean": NAV / "t05_close4.png",
    # Two *different* popup builds, which is why classification needs two rules:
    #   "lobby_popup_dim"  - "PROMO WAKTU TERBATAS": the lobby's Event button is
    #                        still visible but dimmed, so nav:event correlates
    #                        ~0.999 through the overlay and only patch
    #                        brightness (~16 vs ~95) exposes the popup.
    #   "lobby_popup_x"    - "Avatar" overlay: nav:event drops to ~0.36, but its
    #                        own X matches nav:popup_close at 1.000.
    "lobby_popup_dim": NAV / "t01_after_close.png",
    "lobby_popup_x": NAV / "t04_wait.png",
    "entry_page": NAV / "t07_now.png",
    "entry_page_after_confirm": NAV / "play11_after_confirm.png",
    "gameplay": REC / "000020.png",
    "entry_page_heldout": REC / "000037.png",
    "event_hub": NAV / "20261122-204811" / "001_event_menu_OPEN_UNDERSEA.png",
    "round_end": NAV / "play10_now.png",
    "invite_popup": NAV / "20261122-182815" / "002_undersea_restaurant_TAP_MULAI.png",
}


def _score(engine, path: Path, name: str) -> float:
    img = cv2.imread(str(path))
    if img is None:
        pytest.skip(f"frame missing: {path}")
    hits = engine.detect(img, name, threshold=0.0)
    return max((h.confidence for h in hits), default=0.0)


@pytest.fixture(scope="module")
def engine():
    library = TemplateLibrary(ROOT / "assets" / "templates",
                              defaults={"multiscale": [0.9, 1.0, 1.1],
                                        "use_grayscale": True})
    for name in ("nav:gameplay_clock", "nav:event", "nav:popup_close", "button:mulai"):
        if name not in library.templates:
            pytest.skip(f"template missing: {name}")
    return VisionEngine(library, {"confidence_threshold": 0.78,
                                  "multiscale": [0.9, 1.0, 1.1],
                                  "use_grayscale": True})


def test_gameplay_clock_separates_gameplay_from_every_lobby_screen(engine):
    gameplay = _score(engine, FRAMES["gameplay"], "nav:gameplay_clock")
    assert gameplay >= 0.85, f"gameplay clock badge scored {gameplay:.3f}"
    for key in ("lobby_clean", "lobby_popup_dim", "lobby_popup_x",
                "entry_page", "entry_page_heldout"):
        other = _score(engine, FRAMES[key], "nav:gameplay_clock")
        assert other < 0.85, f"{key} scored {other:.3f} on the gameplay clock"


def test_clock_badge_variants_each_cover_one_session_art(engine):
    # Measured live: the badge tint follows the session art. The white-face
    # template scored only 0.786 on a pink-face session, so a single template
    # reported a live gameplay screen as UNKNOWN and the run failed. Each
    # variant must score ~1.0 on its own art and stay under the 0.85 gate on
    # the other variant's art.
    white = ROOT / "logs" / "capture" / "navigator" / "20261122-181823" / \
        "003_gameplay_confirmed_TAP_MULAI.png"
    pink = ROOT / "logs" / "capture" / "navigator" / "20261122-182122" / \
        "002_unknown_TAP_MULAI.png"
    for path in (white, pink):
        if not path.exists():
            pytest.skip(f"frame missing: {path}")

    pairs = [("nav:gameplay_clock", white, pink),
             ("nav:gameplay_clock_pink", pink, white)]
    for name, own, other in pairs:
        own_score = _score(engine, own, name)
        other_score = _score(engine, other, name)
        assert own_score >= 0.85, f"{name} scored {own_score:.3f} on its own art"
        assert other_score < 0.85, f"{name} scored {other_score:.3f} on the other art"

    # Whichever variant matches, the pair must classify both frames as gameplay.
    for path in (white, pink):
        img = cv2.imread(str(path))
        best = max(_score(engine, path, "nav:gameplay_clock"),
                   _score(engine, path, "nav:gameplay_clock_pink"))
        assert best >= 0.85, f"{path.name}: no clock variant cleared the gate ({best:.3f})"


def test_event_button_separates_lobby_from_the_entry_page(engine):
    lobby = _score(engine, FRAMES["lobby_clean"], "nav:event")
    assert lobby >= 0.95, f"lobby Event button scored {lobby:.3f}"
    for key in ("entry_page", "gameplay"):
        other = _score(engine, FRAMES[key], "nav:event")
        assert other < 0.85, f"{key} scored {other:.3f} on the lobby Event button"


def test_popup_close_separates_popups_from_clean_screens(engine):
    popup = _score(engine, FRAMES["lobby_popup_x"], "nav:popup_close")
    assert popup >= 0.85, f"popup close scored {popup:.3f}"
    for key in ("lobby_clean", "entry_page", "gameplay"):
        other = _score(engine, FRAMES[key], "nav:popup_close")
        assert other < 0.85, f"{key} scored {other:.3f} on the popup close control"


def test_event_button_correlates_through_a_dim_popup_so_brightness_must_decide(engine):
    # Documented pitfall, not a bug: CCOEFF is brightness invariant, so the
    # lobby's Event button still scores ~1.0 behind a dimming overlay. Template
    # evidence alone therefore cannot separate "lobby" from "lobby + dim popup";
    # the matched patch's brightness can, which is why observe() checks it.
    clean = cv2.imread(str(FRAMES["lobby_clean"]))
    dimmed = cv2.imread(str(FRAMES["lobby_popup_dim"]))
    if clean is None or dimmed is None:
        pytest.skip("lobby frames missing")

    def patch_mean(img):
        hits = engine.detect(img, "nav:event", threshold=0.0)
        hit = max(hits, key=lambda h: h.confidence)
        b = hit.box
        crop = cv2.cvtColor(img[b.y:b.y2, b.x:b.x2], cv2.COLOR_BGR2GRAY)
        return hit.confidence, float(crop.mean())

    c_conf, c_mean = patch_mean(clean)
    d_conf, d_mean = patch_mean(dimmed)
    # Both screens correlate above the gate...
    assert c_conf >= 0.95 and d_conf >= 0.95
    # ...so brightness is the only thing that tells them apart.
    assert c_mean >= 55.0, f"clean lobby Event button brightness {c_mean:.1f}"
    assert d_mean < 55.0, f"dimmed lobby Event button brightness {d_mean:.1f}"
    assert c_mean - d_mean > 50.0, "brightness separation too small to bet a tap on"


def test_mulai_template_matches_the_live_entry_page_above_its_gate(engine):
    # Measured 0.856 live vs 1.000 on the archived reference: the button art
    # changed between captures, so the gate is 0.80 and the entry page is still
    # separated from the lobby (~0.45) and gameplay (~0.39).
    entry = _score(engine, FRAMES["entry_page"], "button:mulai")
    assert entry >= 0.80, f"live Mulai scored {entry:.3f}"
    for key in ("lobby_clean", "gameplay"):
        other = _score(engine, FRAMES[key], "button:mulai")
        assert other < 0.80, f"{key} scored {other:.3f} on Mulai"


def test_round_confirm_separates_round_end_from_all_other_screens(engine):
    if "nav:round_confirm" not in engine.library.templates:
        pytest.fail("template missing: nav:round_confirm")
    pos = _score(engine, FRAMES["round_end"], "nav:round_confirm")
    assert pos >= 0.85, f"round_end Konfirmasi scored {pos:.3f}"
    for key in ("lobby_clean", "lobby_popup_dim", "lobby_popup_x",
                "event_hub", "entry_page", "entry_page_after_confirm",
                "gameplay", "invite_popup"):
        if not FRAMES[key].exists():
            continue
        other = _score(engine, FRAMES[key], "nav:round_confirm")
        assert other < 0.85, f"{key} scored {other:.3f} on nav:round_confirm"


def test_invite_decline_separates_invite_popup_from_all_other_screens(engine):
    if "nav:invite_decline" not in engine.library.templates:
        pytest.fail("template missing: nav:invite_decline")
    pos = _score(engine, FRAMES["invite_popup"], "nav:invite_decline")
    assert pos >= 0.85, f"invite_popup Tolak scored {pos:.3f}"
    for key in ("lobby_clean", "lobby_popup_dim", "lobby_popup_x",
                "event_hub", "entry_page", "entry_page_after_confirm",
                "gameplay", "round_end"):
        if not FRAMES[key].exists():
            continue
        other = _score(engine, FRAMES[key], "nav:invite_decline")
        assert other < 0.85, f"{key} scored {other:.3f} on nav:invite_decline"


def test_event_resto_separates_event_hub_and_carries_arrow_tap_box(engine):
    import json

    if "nav:event_resto" not in engine.library.templates:
        pytest.fail("template missing: nav:event_resto")
    pos = _score(engine, FRAMES["event_hub"], "nav:event_resto")
    assert pos >= 0.80, f"event_hub scored {pos:.3f} on nav:event_resto"
    for key in ("lobby_clean", "lobby_popup_dim", "lobby_popup_x",
                "entry_page", "entry_page_after_confirm", "gameplay",
                "round_end", "invite_popup"):
        if not FRAMES[key].exists():
            continue
        other = _score(engine, FRAMES[key], "nav:event_resto")
        assert other < 0.80, f"{key} scored {other:.3f} on nav:event_resto"

    meta = json.loads((ROOT / "assets" / "templates" / "nav" / "nav_event_resto.json").read_text(encoding="utf-8"))
    tap_box = meta.get("tap_box") or {}
    cx = int(tap_box["x"] + tap_box["w"] // 2)
    cy = int(tap_box["y"] + tap_box["h"] // 2)
    assert (cx, cy) == (1107, 626)


def test_navigator_observe_classifies_invite_round_end_event_hub_and_entry_real_frames(engine):
    from core.game_navigator import (EVENT_MENU, INVITE_POPUP, ROUND_END,
                                     UNDERSEA_RESTAURANT, GameNavigator)

    class _NoCapture:
        pass

    class _NoCtrl:
        pass

    nav = GameNavigator(_NoCtrl(), _NoCapture(), engine, config={"dry_run": True})
    expected = [
        ("invite_popup", INVITE_POPUP),
        ("round_end", ROUND_END),
        ("event_hub", EVENT_MENU),
        ("entry_page_after_confirm", UNDERSEA_RESTAURANT),
    ]
    for key, want_state in expected:
        path = FRAMES[key]
        if not path.exists():
            pytest.skip(f"frame missing: {path}")
        img = cv2.imread(str(path), cv2.IMREAD_COLOR)
        assert img is not None
        state, _ = nav.observe(img)
        assert state == want_state, f"{key} classified as {state}, expected {want_state}"


def test_event_button_validates_on_both_shifted_lobby_rail_positions(engine):
    from core.game_navigator import LOBBY, GameNavigator

    class _NoCapture:
        pass

    class _NoCtrl:
        pass

    shifted = NAV / "20261122-212521" / "002_lobby_OPEN_EVENT.png"
    for path in (FRAMES["lobby_clean"], shifted):
        if not path.exists():
            pytest.skip(f"frame missing: {path}")
        img = cv2.imread(str(path), cv2.IMREAD_COLOR)
        assert img is not None
        nav = GameNavigator(_NoCtrl(), _NoCapture(), engine, config={"dry_run": True})
        state, signals = nav.observe(img)
        assert state == LOBBY, f"{path.name}: got {state}"
        ok, why = nav._validate_tap(signals["nav:event"], img, img.shape[1], img.shape[0])
        assert ok is True, f"{path.name}: {why}"


def test_sibling_card_brawl_event_tab_frame_classifies_as_event_menu(engine):
    from core.game_navigator import EVENT_MENU, GameNavigator

    class _NoCapture:
        pass

    class _NoCtrl:
        pass

    sibling = NAV / "20261122-222035" / "003_unknown_OPEN_EVENT.png"
    if not sibling.exists():
        pytest.skip(f"frame missing: {sibling}")
    img = cv2.imread(str(sibling), cv2.IMREAD_COLOR)
    assert img is not None
    nav = GameNavigator(_NoCtrl(), _NoCapture(), engine, config={"dry_run": True})
    state, signals = nav.observe(img)
    assert state == EVENT_MENU
    tab = signals["nav:event_resto_tab"]
    assert tab.passed is True
    ok, why = nav._validate_tap(tab, img, img.shape[1], img.shape[0])
    assert ok is True, why

