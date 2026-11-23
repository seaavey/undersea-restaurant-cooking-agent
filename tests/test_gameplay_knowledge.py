"""Contract tests for research-only gameplay facts, not live game correctness."""

from pathlib import Path

import yaml

from core.order_detector import canonical_item

ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE = ROOT / "assets" / "knowledge" / "undersea_restaurant_2026.yaml"
EXPECTED_DISHES = {"burger", "soda", "icecream", "pizza", "fries", "chicken"}
ALLOWED_EVIDENCE = {"LOCAL_REPO", "GUIDE_2026", "COMMUNITY_2025", "COMMUNITY_2026", "UNVERIFIED"}


def load():
    return yaml.safe_load(KNOWLEDGE.read_text(encoding="utf-8"))


def test_research_only_does_not_authorize_runtime_actions():
    data = load()
    assert data["schema_version"] == 1
    assert data["runtime_use"] == "research_only"
    assert all(not recipe["validated_recipe"] for recipe in data["food_catalog"].values())
    assert "Never generate real gesture coordinates from this knowledge file." in data["nonnegotiable"]


def test_menu_matches_canonical_order_detector_aliases():
    food = load()["food_catalog"]
    assert set(food) == EXPECTED_DISHES
    for name, entry in food.items():
        assert canonical_item(name) == name
        for alias in entry["aliases"]:
            assert canonical_item(alias) == name, (alias, name)
        assert entry["evidence"] in ALLOWED_EVIDENCE
        assert entry["reported_base_value"] > 0
        assert entry["reported_station_families"]


def test_gameplay_claims_have_provenance_and_local_validation_gates():
    data = load()
    claims = data["gameplay_claims"]
    assert claims["drag_to_serve"]["evidence"] == "COMMUNITY_2025"
    assert claims["drag_to_serve"]["local_verified"] is False
    assert claims["multiple_items_per_customer"]["local_verified"] is False
    assert claims["rush_order"]["reward_math_locally_verified"] is False
    assert claims["station_slot_counts"]["oven"]["local_verified"] is False
    assert claims["card_meter"]["corresponds_to_seconds"] == "UNVERIFIED"
    assert claims["shortage"]["substitution_policy"] == "UNVERIFIED"
    assert all(value.startswith("https://") or value.startswith("docs/") for value in data["sources"].values())
