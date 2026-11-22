from core.shop_state import (
    Buff, ObservedField, ShopObservation, ShopState, cook_constraints,
    detect_shop_screen, merge_shop_state, recommend_upgrade,
)


def observed(value, confidence=0.9, source="local_screenshot"):
    return ObservedField(value, confidence, source, 1.0)


def test_unknown_state_has_no_constraints_and_blocks_recommendation():
    state = ShopState()
    assert cook_constraints(state).as_dict() == {
        "max_customers": None, "round_seconds": None, "station_capacity": {},
        "unlocked_foods": None, "speed_deltas": {},
    }
    rec = recommend_upgrade(state, observed_concurrent_customers=1)
    assert rec.action == "evidence_blocked"
    assert "max_customers" in rec.blocked_by


def test_guide_observation_is_ignored():
    obs = ShopObservation(fields={"max_customers": observed(3, source="guide")})
    result = merge_shop_state(ShopState(), obs)
    assert result.max_customers is None


def test_verified_observation_populates_constraints():
    obs = ShopObservation(fields={
        "max_customers": observed(3), "round_seconds": observed(90),
        "station_capacity_grill": observed(2), "unlocked_foods": observed(["burger", "pizza"]),
        "speed_delta_burger": observed(-1.0),
    })
    constraints = cook_constraints(merge_shop_state(ShopState(), obs))
    assert constraints.max_customers == 3
    assert constraints.round_seconds == 90.0
    assert constraints.station_capacity == {"grill": 2}
    assert constraints.unlocked_foods == {"burger", "pizza"}
    assert constraints.speed_deltas == {"burger": -1.0}


def test_low_confidence_conflict_does_not_overwrite_verified_value():
    state = merge_shop_state(ShopState(), ShopObservation(fields={"max_customers": observed(3)}))
    state = merge_shop_state(state, ShopObservation(fields={"max_customers": observed(1, 0.3)}))
    assert state.max_customers.value == 3


def test_expired_buff_is_inactive():
    buff = Buff("boost", "income", 1, expires_at=5, confidence=0.9)
    assert not buff.active(5)


def test_recommend_customer_capacity_at_ceiling():
    state = merge_shop_state(ShopState(), ShopObservation(fields={"max_customers": observed(2)}))
    assert recommend_upgrade(state, observed_concurrent_customers=2).action == "increase_customer_capacity"


def test_recommendation_is_deterministic_and_never_spending_language():
    state = merge_shop_state(ShopState(), ShopObservation(fields={"max_customers": observed(2)}))
    rec = recommend_upgrade(state, observed_concurrent_customers=1, station_utilisation={"grill": 0.9})
    assert rec == recommend_upgrade(state, observed_concurrent_customers=1, station_utilisation={"grill": 0.9})
    assert not any(word in str(rec.as_dict()).lower() for word in ("buy", "purchase", "price"))


def test_detect_shop_screen_unknown_without_ui_templates(tmp_path):
    from core.vision_engine import TemplateLibrary

    library = TemplateLibrary(tmp_path)

    class Engine:
        def __init__(self):
            self.library = library

    assert detect_shop_screen(Engine(), None) == ("unknown", 0.0)


def test_multiple_station_and_speed_fields_from_one_frame_are_preserved():
    obs = ShopObservation(fields={
        "station_capacity_oven": observed(3),
        "station_capacity_grill": observed(2),
        "speed_delta_burger": observed(-1.0),
        "speed_delta_pizza": observed(-1.0),
    })
    constraints = cook_constraints(merge_shop_state(ShopState(), obs))
    assert constraints.station_capacity == {"oven": 3, "grill": 2}
    assert constraints.speed_deltas == {"burger": -1.0, "pizza": -1.0}
