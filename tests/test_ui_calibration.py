from pathlib import Path

import cv2

from core.shop_state import ShopState, detect_shop_screen
from core.vision_engine import TemplateLibrary, VisionEngine


ROOT = Path(__file__).resolve().parents[1]
SCREENSHOTS = ROOT / "logs" / "mlbb-calibration"
TEMPLATES = ROOT / "tests" / "fixtures" / "ui_calibration"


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


def test_evidence_ui_anchors_match_only_their_source_frame():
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
    engine = build_engine()
    for filename in EVENT_REWARD_FRAMES:
        image = cv2.imread(str(SCREENSHOTS / filename))
        assert image is not None, filename
        screen, _ = detect_shop_screen(engine, image)
        assert screen == "unknown", (filename, screen)


def test_non_ui_templates_cannot_classify_a_screen():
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
