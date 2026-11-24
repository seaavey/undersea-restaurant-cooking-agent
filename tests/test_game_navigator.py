"""GameNavigator behaviour: screen classification, fail-closed gates, transitions.

These tests use hand-built fakes on purpose (no device, no ticket). They assert
the two properties that matter and that a real run cannot prove on its own:
an unrecognised screen never produces a tap, and a tap is only issued for a
template box that still agrees with its own calibration geometry.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from core.game_navigator import (EVENT_MENU, GAMEPLAY_CONFIRMED,
                                 INVITE_POPUP, LOBBY, ROUND_END,
                                 UNDERSEA_RESTAURANT, GameNavigator,
                                 build_navigator)
from core.types import Box, Detection


class FakeTemplate:
    def __init__(self, path, image):
        self.path = path
        self.image = image


class FakeLibrary:
    def __init__(self, names):
        self.templates = {n: FakeTemplate(_FakePath(n), np.zeros((10, 10), np.uint8))
                          for n in names}


class _FakePath:
    def __init__(self, name):
        self.name = name

    def with_suffix(self, _):
        raise OSError("no sidecar in this fake")


class FakeEngine:
    """Scores come from a scripted dict; nothing is matched for real."""

    def __init__(self, scores, patch_mean=95.0):
        self.scores = dict(scores)
        # Every navigator signal must resolve; an unset one simply scores 0.
        for key in ("nav:gameplay_clock", "nav:gameplay_clock_pink", "button:mulai",
                    "nav:event", "nav:popup_close", "nav:popup_close_promo",
                    "nav:event_resto", "nav:event_resto_tab",
                    "nav:invite_decline", "nav:round_confirm"):
            self.scores.setdefault(key, 0.0)
        self.patch_mean = patch_mean
        self.library = FakeLibrary(list(self.scores))

    def detect(self, img, name, region=None, threshold=None):
        entry = self.scores.get(name, 0.0)
        if isinstance(entry, tuple):
            conf, box = entry
        else:
            conf, box = entry, Box(100, 100, 40, 40)
        if conf <= 0:
            return []
        return [Detection(kind="template", label=name, confidence=conf, box=box,
                          point=box.center, source="template")]


class FakeCapture:
    def __init__(self, frames):
        self.frames = frames
        self.index = 0

    def capture(self):
        png = self.frames[min(self.index, len(self.frames) - 1)]
        self.index += 1
        return type("Frame", (), {"png": png, "width": 1612, "height": 720})()


class FakeController:
    def __init__(self,
                 focus="  mCurrentFocus=Window{6b958cc u0 com.mobile.legends/"
                       "com.moba.unityplugin.MobaGameUnityActivity}"):
        self.taps = []
        self.focus = focus

    def tap(self, x, y):
        self.taps.append((x, y))
        return type("R", (), {"ok": True})()

    def shell(self, *args):
        return self.focus

    def screen_size(self):
        return (1612, 720)


def _png(width=1612, height=720, seed=0, brightness=95):
    """A textured frame with a controllable mean brightness.

    Brightness matters: the navigator reads the matched Event-button patch to
    tell a clean lobby (~95) from one dimmed by an event popup (~16).
    """
    import cv2

    rng = np.random.default_rng(seed)
    base = rng.integers(0, 40, (height, width, 3), dtype=np.uint8)
    img = np.clip(base.astype(np.int16) + brightness, 0, 255).astype(np.uint8)
    return cv2.imencode(".png", img)[1].tobytes()


def _frame(width=1612, height=720, brightness=95):
    """A decoded frame whose Event-button patch is bright enough to mean 'lobby'."""
    from core.screen_capture import decode_png

    return decode_png(_png(width=width, height=height, brightness=brightness))


def _nav(scores, frames=None, forbidden=None, visual_advisor=None, ticket_reader=None, **cfg):
    engine = FakeEngine(scores)
    capture = FakeCapture(frames or [_png()])
    controller = FakeController()
    config = {"dry_run": False, "settle_seconds": 0, "poll_interval": 0,
              "transition_timeout": 0.05, "max_steps": 4}
    config.update(cfg)
    nav = GameNavigator(controller, capture, engine, config=config,
                        sleep=lambda s: None, forbidden=forbidden,
                        visual_advisor=visual_advisor, ticket_reader=ticket_reader)
    return nav, controller


# --------------------------------------------------------------- classification
CLOCK_BADGE_FRAME = (Path(__file__).resolve().parents[1] / "logs" / "capture" /
                     "navigator" / "20261123-221005" / "002_unknown_TAP_MULAI.png")


@pytest.mark.skipif(not CLOCK_BADGE_FRAME.exists(),
                    reason="post-Mulai capture not present (logs/ is gitignored)")
def test_live_event_clock_badge_scale_matches_post_mulai_gameplay_capture():
    import cv2
    from core.vision_engine import TemplateLibrary, VisionEngine

    img = cv2.imread(str(CLOCK_BADGE_FRAME))
    assert img is not None, "post-Mulai capture required for this regression"
    nav, _ = _nav({})
    nav.engine = VisionEngine(TemplateLibrary("assets/templates"))
    state, signals = nav.observe(img)
    assert signals["nav:gameplay_clock"].confidence >= 0.85
    assert state == GAMEPLAY_CONFIRMED


def test_gameplay_clock_outranks_every_lobby_signal():
    nav, _ = _nav({"nav:gameplay_clock": 0.99, "button:mulai": 0.99,
                   "nav:event": 0.99, "nav:popup_close": 0.0})
    state, _ = nav.observe(_frame())
    assert state == GAMEPLAY_CONFIRMED


def test_popup_outranks_lobby_because_event_correlates_through_the_overlay():
    # Measured: nav:event scores 0.999 behind a popup, so the popup must win.
    nav, _ = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.0,
                   "nav:event": 0.999, "nav:popup_close": 1.0})
    state, _ = nav.observe(_frame())
    assert state == "POPUP"


def test_mulai_presence_means_undersea_entry_page():
    nav, _ = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.856,
                   "nav:event": 0.381, "nav:popup_close": 0.569})
    state, _ = nav.observe(_frame())
    assert state == UNDERSEA_RESTAURANT


def test_restaurant_entry_button_outranks_persistent_restaurant_sidebar_tab():
    # The sidebar selection remains visible on the restaurant page, so it is
    # weaker evidence than the measured Mulai button.
    nav, _ = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.925,
                   "nav:event": 0.0, "nav:popup_close": 0.0,
                   "nav:event_resto_tab": 0.925})
    state, _ = nav.observe(_frame())
    assert state == UNDERSEA_RESTAURANT


def test_event_button_alone_means_lobby():
    nav, _ = _nav({"nav:gameplay_clock": 0.473, "button:mulai": 0.450,
                   "nav:event": 1.0, "nav:popup_close": 0.606})
    state, _ = nav.observe(_frame())
    assert state == LOBBY


def test_unrecognised_screen_is_unknown_not_guessed():
    nav, _ = _nav({"nav:gameplay_clock": 0.4, "button:mulai": 0.4,
                   "nav:event": 0.4, "nav:popup_close": 0.4})
    state, _ = nav.observe(_frame())
    assert state == "UNKNOWN"


# ------------------------------------------------------------------- fail closed
def test_unknown_screen_sends_zero_taps():
    nav, controller = _nav({"nav:gameplay_clock": 0.2, "button:mulai": 0.2,
                            "nav:event": 0.2, "nav:popup_close": 0.2})
    result = nav.run()
    assert result.status == "unknown_screen"
    assert controller.taps == []
    assert result.reached is False


def test_tap_refused_when_matched_box_disagrees_with_calibration():
    # Matched box centre (120,120) is nowhere near the calibrated centre (109,344).
    nav, controller = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.0,
                            "nav:event": (1.0, Box(80, 80, 80, 80)),
                            "nav:popup_close": 0.0})
    meta = {"source_box": {"x": 70, "y": 300, "w": 78, "h": 88},
            "calibration_size": [1612, 720], "threshold": 0.95}
    nav.engine.library.templates["nav:event"].path = _MetaPath(meta)
    signal = nav._read_signal(np.zeros((720, 1612, 3), np.uint8), "nav:event")
    ok, why = nav._validate_tap(signal, np.zeros((720, 1612, 3), np.uint8), 1612, 720)
    assert ok is False
    assert "calibrated centre" in why


def test_forbidden_region_blocks_a_perfectly_matched_control():
    # The matched box sits exactly on the calibrated control, so geometry passes
    # and only the forbidden region can refuse the tap.
    frames = [_png(seed=1)]
    nav, controller = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.0,
                            "nav:event": (1.0, Box(70, 300, 78, 88)),
                            "nav:popup_close": 0.0},
                           frames=frames,
                           forbidden=[Box(0, 0, 1612, 720)])
    meta = {"source_box": {"x": 70, "y": 300, "w": 78, "h": 88},
            "calibration_size": [1612, 720], "threshold": 0.95}
    nav.engine.library.templates["nav:event"].path = _MetaPath(meta)
    signal = nav._read_signal(np.zeros((720, 1612, 3), np.uint8), "nav:event")
    ok, why = nav._validate_tap(signal, np.zeros((720, 1612, 3), np.uint8), 1612, 720)
    assert ok is False
    assert "forbidden" in why


def test_template_without_calibration_geometry_refuses_the_tap():
    nav, _ = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.0,
                   "nav:event": 1.0, "nav:popup_close": 0.0})
    signal = nav._read_signal(np.zeros((720, 1612, 3), np.uint8), "nav:event")
    ok, why = nav._validate_tap(signal, np.zeros((720, 1612, 3), np.uint8), 1612, 720)
    assert ok is False


def test_dry_run_taps_nothing_but_reports_the_action_it_would_take():
    # At the lobby, a dry run must report the planned OPEN_EVENT tap and stop --
    # not loop until the step budget runs out (that bug hid itself on device).
    nav, controller = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.0,
                            "nav:event": 1.0, "nav:popup_close": 0.0},
                           dry_run=True)
    result = nav.run()
    assert controller.taps == []
    assert result.status == "dry_run"
    assert result.final_state == LOBBY
    assert len(result.steps) == 1
    assert result.steps[0].action == "OPEN_EVENT"
    assert result.steps[0].tapped is False


# ------------------------------------------------------------- ticket discipline
def test_navigation_stops_at_entry_screen_without_spending_a_ticket():
    nav, controller = _nav({"nav:gameplay_clock": 0.0, "button:mulai": 0.856,
                            "nav:event": 0.381, "nav:popup_close": 0.0})
    result = nav.run()
    assert result.status == "entry_ready"
    assert result.ticket_spent is False
    assert result.gameplay_proven is False
    assert controller.taps == []


def test_stdlib_logger_is_accepted_and_never_crashes_a_tap():
    # Bug that cost a live run: main.py passes a logging.Logger (not callable),
    # so the run crashed *after* the tap was already sent. Logging a tap must
    # never be what breaks navigation.
    import logging

    engine = FakeEngine({"nav:gameplay_clock": 0.0, "button:mulai": 0.0,
                         "nav:event": 1.0, "nav:popup_close": 0.0})
    logger = logging.getLogger("test.navigator.crash")
    nav = GameNavigator(FakeController(), FakeCapture([_png()]), engine,
                        config={"dry_run": True, "poll_interval": 0}, logger=logger,
                        sleep=lambda s: None)
    result = nav.run()
    assert result.status == "dry_run"


def test_wait_ignores_unknown_transition_frames_and_reaches_the_settled_screen():
    # Bug that hit a live run: the frame right after the Event tap is a
    # transition frame (nav:event 0.38, button:mulai 0.85 but not yet the page).
    # Accepting UNKNOWN as a target ended the wait early and reported a reached
    # page as unknown_screen. The wait must keep polling until a KNOWN state.
    class ScriptedEngine(FakeEngine):
        """Screen script: lobby -> transition -> transition -> entry page."""

        # one observe() reads 5 signals, so each frame costs 5 detect() calls
        SCREEN = {0: "lobby", 1: "transition", 2: "transition", 3: "entry"}

        def __init__(self):
            super().__init__({"nav:gameplay_clock": 0.0, "button:mulai": 0.0,
                              "nav:event": 1.0, "nav:popup_close": 0.0})
            self.calls = 0

        def detect(self, img, name, region=None, threshold=None):
            frame_no = self.calls // len(self.scores)
            self.calls += 1
            screen = self.SCREEN.get(frame_no, "entry")
            if name == "nav:event":
                conf = 1.0 if screen == "lobby" else 0.0
            elif name == "button:mulai":
                conf = 0.856 if screen == "entry" else 0.0
            else:
                conf = 0.0
            if conf <= 0:
                return []
            box = Box(70, 300, 78, 88) if name == "nav:event" else Box(1301, 620, 207, 54)
            return [Detection(kind="template", label=name, confidence=conf, box=box,
                              point=box.center, source="template")]

    engine = ScriptedEngine()
    nav = GameNavigator(FakeController(), FakeCapture([_png()]), engine,
                        config={"dry_run": False, "poll_interval": 0,
                                "transition_timeout": 5, "max_steps": 4},
                        sleep=lambda s: None)
    # Real templates carry sidecar geometry; the fail-closed gate refuses a tap
    # without it, so the fake must supply what a harvested template would.
    nav.engine.library.templates["nav:event"].path = _MetaPath(
        {"source_box": {"x": 70, "y": 300, "w": 78, "h": 88},
         "calibration_size": [1612, 720], "threshold": 0.95})
    result = nav.run()
    assert result.final_state == UNDERSEA_RESTAURANT
    assert result.status == "entry_ready"


def test_mulai_tap_does_not_accept_the_entry_page_as_success():
    # Bug that hit a live run: UNDERSEA_RESTAURANT was in the wanted set, so the
    # tap was reported as "reached UNDersea" while the page was still drawn and
    # the run never learned whether the ticket bought a session.
    class StuckEngine(FakeEngine):
        """Entry page stays on screen for a while, then gameplay appears."""

        def __init__(self):
            super().__init__({"nav:gameplay_clock": 0.0, "button:mulai": 0.856,
                              "nav:event": 0.0, "nav:popup_close": 0.0})
            self.calls = 0

        def detect(self, img, name, region=None, threshold=None):
            frame_no = self.calls // len(self.scores)
            self.calls += 1
            if name == "button:mulai":
                conf = 0.856 if frame_no < 2 else 0.0
            elif name == "nav:gameplay_clock":
                conf = 0.95 if frame_no >= 2 else 0.0
            else:
                conf = 0.0
            if conf <= 0:
                return []
            box = Box(1301, 620, 207, 54) if name == "button:mulai" else Box(661, 3, 52, 52)
            return [Detection(kind="template", label=name, confidence=conf, box=box,
                              point=box.center, source="template")]

    engine = StuckEngine()
    nav = GameNavigator(FakeController(), FakeCapture([_png()]), engine,
                        config={"dry_run": False, "poll_interval": 0,
                                "transition_timeout": 5, "max_steps": 4,
                                "allow_ticket_spend": True},
                        sleep=lambda s: None)
    nav.engine.library.templates["button:mulai"].path = _MetaPath(
        {"source_box": {"x": 1301, "y": 620, "w": 207, "h": 54},
         "calibration_size": [1612, 720], "threshold": 0.80})
    result = nav.run()
    assert result.final_state == GAMEPLAY_CONFIRMED
    assert result.gameplay_proven is True
    assert result.ticket_spent is True


def test_emergency_stop_halts_the_run():
    nav, controller = _nav({"nav:gameplay_clock": 0.2, "button:mulai": 0.2,
                            "nav:event": 0.2, "nav:popup_close": 0.2})
    nav.emergency_stop()
    result = nav.run()
    assert result.status == "stopped"
    assert controller.taps == []


class _MetaPath:
    """A path whose sidecar JSON reads back as `meta`."""

    def __init__(self, meta):
        import json
        import tempfile
        from pathlib import Path

        self._dir = tempfile.mkdtemp()
        self._meta = meta
        self._json = json.dumps(meta)
        self.path = Path(self._dir) / "tpl.png"

    name = "tpl"

    def with_suffix(self, _):
        import tempfile
        from pathlib import Path

        p = Path(tempfile.mkdtemp()) / "tpl.json"
        p.write_text(self._json, encoding="utf-8")
        return p


# --------------------------------------------------- new states & safety gates
def test_invite_popup_outranks_mulai_and_taps_decline():
    class InviteToEntryEngine(FakeEngine):
        def __init__(self):
            super().__init__({"button:mulai": 0.886, "nav:invite_decline": 1.0})
            self.calls = 0

        def detect(self, img, name, region=None, threshold=None):
            frame_no = self.calls // len(self.scores)
            self.calls += 1
            # First two observes (run + _tap_and_verify) see invite popup; wait sees clean entry
            if frame_no < 2:
                if name == "nav:invite_decline":
                    b = Box(584, 464, 197, 44)
                    return [Detection("template", name, 1.0, b, b.center, source="template")]
                if name == "button:mulai":
                    b = Box(1301, 620, 207, 54)
                    return [Detection("template", name, 0.886, b, b.center, source="template")]
                return []
            if name == "button:mulai":
                b = Box(1301, 620, 207, 54)
                return [Detection("template", name, 0.886, b, b.center, source="template")]
            return []

    engine = InviteToEntryEngine()
    engine.library.templates["nav:invite_decline"].path = _MetaPath(
        {"source_box": {"x": 584, "y": 464, "w": 197, "h": 44},
         "calibration_size": [1612, 720], "threshold": 0.85})
    nav = GameNavigator(FakeController(), FakeCapture([_png()]), engine,
                        config={"dry_run": False, "poll_interval": 0,
                                "transition_timeout": 5, "max_steps": 4},
                        sleep=lambda s: None)
    state, _ = nav.observe(_frame())
    assert state == INVITE_POPUP
    engine.calls = 0
    result = nav.run()
    assert result.status == "entry_ready"
    assert result.final_state == UNDERSEA_RESTAURANT
    assert nav.controller.taps == [(682, 486)]


def test_round_end_outranks_clock_and_taps_konfirmasi():
    class RoundEndToEntryEngine(FakeEngine):
        def __init__(self):
            super().__init__({"nav:gameplay_clock": 0.86, "nav:round_confirm": 1.0})
            self.calls = 0

        def detect(self, img, name, region=None, threshold=None):
            frame_no = self.calls // len(self.scores)
            self.calls += 1
            if frame_no < 2:
                if name == "nav:round_confirm":
                    b = Box(685, 576, 236, 54)
                    return [Detection("template", name, 1.0, b, b.center, source="template")]
                if name == "nav:gameplay_clock":
                    b = Box(661, 3, 52, 52)
                    return [Detection("template", name, 0.86, b, b.center, source="template")]
                return []
            if name == "button:mulai":
                b = Box(1301, 620, 207, 54)
                return [Detection("template", name, 0.88, b, b.center, source="template")]
            return []

    engine = RoundEndToEntryEngine()
    engine.library.templates["nav:round_confirm"].path = _MetaPath(
        {"source_box": {"x": 685, "y": 576, "w": 236, "h": 54},
         "calibration_size": [1612, 720], "threshold": 0.85})
    nav = GameNavigator(FakeController(), FakeCapture([_png()]), engine,
                        config={"dry_run": False, "poll_interval": 0,
                                "transition_timeout": 5, "max_steps": 4},
                        sleep=lambda s: None)
    state, _ = nav.observe(_frame())
    assert state == ROUND_END
    engine.calls = 0
    result = nav.run()
    assert result.status == "entry_ready"
    assert result.final_state == UNDERSEA_RESTAURANT
    assert nav.controller.taps == [(803, 603)]


def test_event_menu_taps_arrow_tap_box_then_falls_back_to_left_tab_and_stops_instead_of_looping():
    class StuckEventHubEngine(FakeEngine):
        def __init__(self):
            super().__init__({"nav:event_resto": 1.0, "nav:event_resto_tab": 1.0})
            # Remove nav:event_resto_tab from thresholds-tracked defaults? FakeEngine only injects
            # it into library.templates; GameNavigator must NOT classify with it.

        def detect(self, img, name, region=None, threshold=None):
            if name == "nav:event_resto":
                b = Box(836, 596, 290, 51)
                return [Detection("template", name, 1.0, b, b.center, source="template")]
            if name == "nav:event_resto_tab":
                b = Box(160, 310, 128, 68)
                return [Detection("template", name, 1.0, b, b.center, source="template")]
            return []

    engine = StuckEventHubEngine()
    engine.library.templates["nav:event_resto"].path = _MetaPath(
        {"source_box": {"x": 836, "y": 596, "w": 290, "h": 51},
         "tap_box": {"x": 1089, "y": 608, "w": 36, "h": 36},
         "calibration_size": [1612, 720], "threshold": 0.80})
    engine.library.templates["nav:event_resto_tab"].path = _MetaPath(
        {"source_box": {"x": 160, "y": 310, "w": 128, "h": 68},
         "calibration_size": [1612, 720], "threshold": 0.85})
    ctrl = FakeController()
    nav = GameNavigator(ctrl, FakeCapture([_png()]), engine,
                        config={"dry_run": False, "poll_interval": 0,
                                "transition_timeout": 0.02, "max_steps": 12},
                        sleep=lambda s: None)
    result = nav.run()
    assert result.status == "failed"
    assert result.final_state == EVENT_MENU
    # 1st tap: arrow tap_box center (1107, 626); 2nd tap: left tab center (224, 344); then stops!
    assert ctrl.taps == [(1107, 626), (224, 344)]


def test_the_configured_threshold_governs_over_a_sidecar_threshold():
    """A sidecar `threshold` must not silently override `navigator.*_threshold`.

    The two disagreed in the shipped tree: config said `mulai_threshold: 0.80`,
    the `button_mulai.json` sidecar said `0.85`. Because `self.thresholds` is
    always populated from config, the sidecar won every time and the config knob
    was dead. Measured on every saved navigator capture, labelled by the hub's
    own card (`nav:event_resto`):

        HUB   n=16  button:mulai 0.411-0.436
        ENTRY n=53  button:mulai 0.829-0.960

    0.85 rejected 10 of 53 real entry pages; a rejected entry page fell through
    to the sidebar-tab branch, was classified EVENT_MENU, and the run died with
    "no untried Event Hub target left on EVENT_MENU" while already standing on
    that page (ticket unspent). Geometry still comes from the sidecar.
    """
    nav, _ = _nav({"button:mulai": 0.0}, mulai_threshold=0.80)
    nav.engine.library.templates["button:mulai"].path = _MetaPath(
        {"source_box": {"x": 1257, "y": 602, "w": 276, "h": 92},
         "calibration_size": [1612, 720], "threshold": 0.85})
    sig = nav._read_signal(np.zeros((720, 1612, 3), np.uint8), "button:mulai")
    assert sig.threshold == 0.80, "the configured threshold is the governing one"
    assert sig.source_box is not None, "geometry must still come from the sidecar"


def test_an_entry_page_scoring_below_the_sidecar_value_is_still_recognised():
    """0.84 is a real entry-page score; it must not be treated as the hub.

    Three saved captures score 0.829 and four more sit in 0.840-0.844 — all real
    entry pages. With the governing threshold at the configured 0.80 they are
    recognised, and observe() no longer falls through to the tab branch.
    """
    nav, ctrl = _nav({"button:mulai": 0.84, "nav:event_resto": 0.0,
                      "nav:event_resto_tab": 0.926}, mulai_threshold=0.80)
    nav.engine.library.templates["button:mulai"].path = _MetaPath(
        {"calibration_size": [1612, 720], "threshold": 0.85})
    state, sig = nav.observe(_frame())
    assert state == UNDERSEA_RESTAURANT
    assert ctrl.taps == [], "classification alone must never tap"


def test_the_hub_is_still_not_mistaken_for_an_entry_page():
    """The lowered gate must keep the real hub on EVENT_MENU: it scores 0.411-0.436."""
    nav, _ = _nav({"button:mulai": 0.43, "nav:event_resto": 1.0,
                   "nav:event_resto_tab": 1.0}, mulai_threshold=0.80)
    nav.engine.library.templates["button:mulai"].path = _MetaPath(
        {"calibration_size": [1612, 720], "threshold": 0.85})
    state, _ = nav.observe(_frame())
    assert state == EVENT_MENU


def test_a_tab_only_screen_never_taps_mulai_without_a_ticket_precheck():
    """A recognised entry page must still pass the ticket gate before any tap.

    `allow_ticket_spend` authorises the tap and the ticket reader must return a
    known positive balance. Here it returns None, so the run must stop with zero
    gestures — recognising the screen never becomes a way to spend blind.
    """
    nav, ctrl = _nav({"nav:event_resto_tab": 0.926, "button:mulai": 0.95},
                     ticket_reader=lambda: None)
    nav.allow_ticket_spend = True
    result = nav.run()
    assert result.ticket_spent is False
    assert ctrl.taps == [], "no readable ticket means no Mulai tap"


def test_unknown_screen_calls_visual_advisor_read_only_and_sends_zero_taps():
    advisor_calls = []

    class FakeDiag:
        def as_dict(self):
            return {"screen_class": "OTHER", "summary": "mystery modal",
                    "recommended_safe_action": "STOP", "reason": "unrecognized"}

    class FakeAdvisor:
        def diagnose_screen(self, png_bytes, signals=None):
            advisor_calls.append((len(png_bytes), signals))
            return FakeDiag()

    nav, ctrl = _nav({"nav:gameplay_clock": 0.2, "button:mulai": 0.2,
                      "nav:event": 0.2, "nav:popup_close": 0.2},
                     visual_advisor=FakeAdvisor())
    result = nav.run()
    assert result.status == "unknown_screen"
    assert ctrl.taps == []
    assert len(advisor_calls) == 1
    assert result.jev_diagnosis is not None
    assert result.jev_diagnosis["screen_class"] == "OTHER"


def test_build_navigator_loads_forbidden_regions_from_layout_profile(tmp_path):
    from core.config import load_config

    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        "name: test\nbase_width: 1612\nbase_height: 720\n"
        "forbidden:\n  - {x: 1445, y: 16, w: 34, h: 33}\n",
        encoding="utf-8",
    )
    cfg = load_config(None, overrides={"vision": {"profile_path": str(profile_path)}})
    nav = build_navigator(cfg, FakeController(), FakeCapture([_png()]), FakeEngine({}), dry_run=True)
    assert len(nav.forbidden) == 1
    assert nav.forbidden[0].as_tuple() == (1445, 16, 34, 33)


def test_mulai_tap_refused_when_ticket_reader_reports_zero_or_unknown():
    from core.ticket_guard import TicketReading

    for bad_reading in (TicketReading(0, 0.95), TicketReading(None, 0.0), None):
        engine = FakeEngine({"button:mulai": (0.90, Box(1301, 620, 207, 54))})
        engine.library.templates["button:mulai"].path = _MetaPath(
            {"source_box": {"x": 1301, "y": 620, "w": 207, "h": 54},
             "calibration_size": [1612, 720], "threshold": 0.80})
        ctrl = FakeController()
        nav = GameNavigator(ctrl, FakeCapture([_png()]), engine,
                            config={"dry_run": False, "poll_interval": 0,
                                    "transition_timeout": 0.05, "allow_ticket_spend": True},
                            sleep=lambda s: None,
                            ticket_reader=lambda r=bad_reading: r)
        result = nav.run()
        assert ctrl.taps == []
        assert result.ticket_spent is False
        assert result.status in {"no_tickets", "failed"}


def test_allowed_region_accepts_shifted_rail_button_and_rejects_off_rail():
    allowed = {"x": 65, "y": 150, "w": 90, "h": 260}
    meta = {
        "source_box": {"x": 70, "y": 300, "w": 78, "h": 88},
        "allowed_region": allowed,
        "calibration_size": [1612, 720],
        "threshold": 0.80,
    }
    blank = np.zeros((720, 1612, 3), dtype=np.uint8)

    # Shifted up on left rail -> (109, 202) accepted
    nav_ok, _ = _nav({"nav:event": (0.912, Box(70, 158, 78, 88))})
    nav_ok.engine.library.templates["nav:event"].path = _MetaPath(meta)
    sig_ok = nav_ok._read_signal(blank, "nav:event")
    ok, why = nav_ok._validate_tap(sig_ok, blank, 1612, 720)
    assert ok is True, why

    # Off rail horizontally (300, 202) or in top bar (109, 80) -> refused
    for bad_box in (Box(261, 158, 78, 88), Box(70, 36, 78, 88)):
        nav_bad, _ = _nav({"nav:event": (0.95, bad_box)})
        nav_bad.engine.library.templates["nav:event"].path = _MetaPath(meta)
        sig_bad = nav_bad._read_signal(blank, "nav:event")
        ok_bad, why_bad = nav_bad._validate_tap(sig_bad, blank, 1612, 720)
        assert ok_bad is False
        assert "allowed region" in why_bad


def test_sibling_event_tab_classifies_as_event_menu_and_taps_resto_tab():
    class SiblingTabEngine(FakeEngine):
        def __init__(self):
            super().__init__({})
            self.step_idx = 0

        def detect(self, img, name, region=None, threshold=None):
            # Phase 0: Event Hub opened onto sibling tab (only nav:event_resto_tab matches)
            # Phase 1+: After tapping OPEN_UNDERSEA_TAB, button:mulai matches
            phase = self.step_idx // len(self.scores)
            self.step_idx += 1
            if phase == 0 and name == "nav:event_resto_tab":
                b = Box(160, 202, 128, 68)
                return [Detection("template", name, 0.94, b, b.center, source="template")]
            if phase >= 1 and name == "button:mulai":
                b = Box(1301, 620, 207, 54)
                return [Detection("template", name, 0.90, b, b.center, source="template")]
            return []

    engine = SiblingTabEngine()
    engine.library.templates["nav:event_resto_tab"].path = _MetaPath({
        "source_box": {"x": 160, "y": 310, "w": 128, "h": 68},
        "allowed_region": {"x": 140, "y": 140, "w": 170, "h": 340},
        "calibration_size": [1612, 720],
        "threshold": 0.85,
    })
    ctrl = FakeController()
    nav = GameNavigator(ctrl, FakeCapture([_png()]), engine,
                        config={"dry_run": False, "poll_interval": 0, "transition_timeout": 0.05},
                        sleep=lambda s: None)
    res = nav.run()
    assert res.status == "entry_ready"
    assert res.final_state == UNDERSEA_RESTAURANT
    assert ctrl.taps == [(224, 236)]


def test_lobby_settle_waits_once_and_closes_delayed_popup_before_opening_event():
    class DelayedPopupEngine(FakeEngine):
        def __init__(self):
            super().__init__({})
            self.calls = 0

        def detect(self, img, name, region=None, threshold=None):
            # Capture 0: LOBBY clean -> sleeps 5s
            # Capture 1 (after 5s wait): delayed POPUP appeared! -> closes X
            # Capture 2+ (after closing X): LOBBY clean -> opens Event
            # Capture 4+ (after Event tap): UNDERSEA_RESTAURANT
            phase = self.calls // len(self.scores)
            self.calls += 1
            if phase == 0 and name == "nav:event":
                b = Box(70, 300, 78, 88)
                return [Detection("template", name, 0.98, b, b.center, source="template")]
            if phase == 1:
                if name == "nav:popup_close":
                    b = Box(1376, 25, 68, 68)
                    return [Detection("template", name, 0.99, b, b.center, source="template")]
                return []
            if phase in (2, 3, 4) and name == "nav:event":
                # wait loop after close (phase 2) + pre-tap observe (phase 3)
                # wait loop after OPEN_EVENT uses phase 5+
                if phase <= 4:
                    b = Box(70, 300, 78, 88)
                    return [Detection("template", name, 0.98, b, b.center, source="template")]
            if phase >= 5 and name == "button:mulai":
                b = Box(1301, 620, 207, 54)
                return [Detection("template", name, 0.92, b, b.center, source="template")]
            return []

    sleeps = []
    engine = DelayedPopupEngine()
    engine.library.templates["nav:popup_close"].path = _MetaPath({
        "source_box": {"x": 1376, "y": 25, "w": 68, "h": 68},
        "calibration_size": [1612, 720], "threshold": 0.85,
    })
    engine.library.templates["nav:event"].path = _MetaPath({
        "source_box": {"x": 70, "y": 300, "w": 78, "h": 88},
        "calibration_size": [1612, 720], "threshold": 0.95,
    })
    ctrl = FakeController()
    t = [0.0]

    def fake_clock():
        t[0] += 0.01
        return t[0]

    nav = GameNavigator(ctrl, FakeCapture([_png()]), engine,
                        config={"dry_run": False, "poll_interval": 0,
                                "lobby_settle_seconds": 5.0, "transition_timeout": 0.5},
                        clock=fake_clock,
                        sleep=lambda s: sleeps.append(s))
    res = nav.run()
    assert res.status == "entry_ready"
    assert sleeps.count(5.0) == 1
    assert ctrl.taps == [(1410, 59), (109, 344)]

