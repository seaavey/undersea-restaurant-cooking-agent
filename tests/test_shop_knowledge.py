"""Research-only shop data: ensure no prices/unknowns become live purchase instructions."""
from pathlib import Path
import yaml

PATH = Path(__file__).resolve().parents[1] / "assets/knowledge/shop_upgrades_2026.yaml"

def test_shop_knowledge_keeps_provenance_and_unknown_costs():
    data = yaml.safe_load(PATH.read_text(encoding="utf-8"))
    assert data["runtime_use"] == "research_only"
    assert data["customer_upgrade"]["prices"] == "unknown"
    levels = data["customer_upgrade"]["reported"]
    assert [x["max_concurrent_customers"] for x in levels] == [1, 2, 3, 3]
    assert all(x["local_verified"] is False for x in levels)
    assert len(data["required_local_evidence"]) >= 3
    assert any("Never click buy" in entry for entry in data["safety"])

def test_shop_slot_count_not_hardcoded_as_live_truth():
    data = yaml.safe_load(PATH.read_text(encoding="utf-8"))
    for info in data["station_capacity"].values():
        assert info["local_verified"] is False
