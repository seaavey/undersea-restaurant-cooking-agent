from pathlib import Path

import cv2
import pytest

from core.shop_state import ShopState, detect_shop_screen
from core.vision_engine import TemplateLibrary, VisionEngine


ROOT = Path(__file__).resolve().parents[1]
SCREENSHOTS = ROOT / "logs" / "mlbb-calibration"
TEMPLATES = ROOT / "assets" / "fixtures" / "ui_calibration"


EXPECTED = {
    "initial.png": "main_lobby_event_nav",
    "restaurant_menu.png": "restaurant_hub",
    "after_back.png": "restaurant_hub",
    "hub.png": "restaurant_hub",
    "manager.png": "leaderboard",
    "quest.png": "quest",
    "restaurant_hub2.png": "main_lobby_event_nav",
}

EVENT_REWARD_FRAMES = ("event.png", "current.png", "restaurant.png", "shop.png")


def build_engine() -> VisionEngine:
    return VisionEngine(TemplateLibrary(TEMPLATES), {"confidence_threshold": 0.98})




def require_local_screenshots(*filenames: str) -> None:
    """Skip only the private full-frame checks when ignored local evidence is absent."""
    missing = [name for name in filenames if not (SCREENSHOTS / name).is_file()]
    if missing:
        pytest.skip("optional private screenshot fixtures unavailable: " + ", ".join(missing))


def test_tracked_ui_crops_are_classified_without_private_screenshots():
    """Always runs on CI: classify committed privacy-minimized anchors."""
    engine = build_engine()
    for stem, expected in (
        ("main_lobby_event_nav", "main_lobby_event_nav"),
        ("restaurant_hub_title", "restaurant_hub"),
        ("leaderboard_title", "leaderboard"),
        ("quest_title", "quest"),
    ):
        image = cv2.imread(str(TEMPLATES / (stem + ".png")))
        assert image is not None, stem
        screen, confidence = detect_shop_screen(engine, image)
        assert screen == expected, stem
        assert confidence >= 0.98, (stem, confidence)

def test_evidence_ui_anchors_match_only_their_source_frame():
    require_local_screenshots(*EXPECTED)
    engine = build_engine()
    measured = {}
    for filename, expected_screen in EXPECTED.items():
        image = cv2.imread(str(SCREENSHOTS / filename))
        assert image is not None, filename
        screen, confidence = detect_shop_screen(engine, image)
        assert screen == expected_screen, filename
        if expected_screen == "unknown":
            assert confidence == 0.0, filename
        else:
            assert confidence >= 0.98, filename
        measured[filename] = confidence
    print("UI anchor match scores:", {name: round(score, 4) for name, score in measured.items()})


def test_event_reward_frames_are_not_misclassified_as_a_restaurant_shop():
    require_local_screenshots(*EVENT_REWARD_FRAMES)
    engine = build_engine()
    for filename in EVENT_REWARD_FRAMES:
        image = cv2.imread(str(SCREENSHOTS / filename))
        assert image is not None, filename
        screen, _ = detect_shop_screen(engine, image)
        assert screen == "unknown", (filename, screen)


def test_non_ui_templates_cannot_classify_a_screen():
    require_local_screenshots("shop.png")
    image = cv2.imread(str(SCREENSHOTS / "shop.png"))
    assert image is not None
    engine = build_engine()
    # Neither event/reward view has a discriminative screen title anchor, so
    # neither may be labelled as a Restaurant Upgrade Shop or Event Shop.
    assert detect_shop_screen(engine, image) == ("unknown", 0.0)
    assert detect_shop_screen(engine, image, names=["order:burger"]) == ("unknown", 0.0)


def test_evidence_does_not_promote_account_values_into_shop_state():
    # Known screenshot facts (partner count, leaderboard score, event currency,
    # reward costs, one start ticket) are intentionally not upgrade observations.
    state = ShopState()
    assert state.max_customers is None
    assert state.station_capacity == {}
    assert state.food_coins is None
