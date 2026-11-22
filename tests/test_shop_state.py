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


def test_lower_confidence_read_cannot_replace_individual_station_or_speed():
    first = ShopObservation(fields={
        "station_capacity_oven": observed(3, confidence=0.95),
        "station_capacity_grill": observed(2, confidence=0.9),
        "speed_delta_burger": observed(-2.0, confidence=0.95),
        "speed_delta_pizza": observed(-1.0, confidence=0.9),
    })
    weaker = ShopObservation(fields={
        "station_capacity_oven": observed(1, confidence=0.6),
        "station_capacity_grill": observed(4, confidence=0.96),
        "speed_delta_burger": observed(0.0, confidence=0.6),
        "speed_delta_pizza": observed(-3.0, confidence=0.96),
    })
    state = merge_shop_state(merge_shop_state(ShopState(), first), weaker)
    constraints = cook_constraints(state)
    assert constraints.station_capacity == {"oven": 3, "grill": 4}
    assert constraints.speed_deltas == {"burger": -2.0, "pizza": -3.0}
    assert state.station_capacity["oven"].confidence == 0.95
    assert state.speed_delta_confidence == {"burger": 0.95, "pizza": 0.96}


def test_speed_confidence_survives_save_reload(tmp_path):
    path = tmp_path / "shop.json"
    state = merge_shop_state(ShopState(), ShopObservation(fields={
        "speed_delta_burger": observed(-2.0, confidence=0.95),
    }))
    state.save(path)
    reloaded = ShopState.load(path)
    assert reloaded.speed_delta_confidence == {"burger": 0.95}
    weaker = ShopObservation(fields={"speed_delta_burger": observed(0.0, confidence=0.6)})
    assert merge_shop_state(reloaded, weaker).speed_deltas == {"burger": -2.0}


def test_legacy_speed_file_without_confidence_remains_loadable():
    state = ShopState.from_dict({"speed_deltas": {"burger": -1.0}})
    assert state.speed_deltas == {"burger": -1.0}
    updated = merge_shop_state(state, ShopObservation(fields={
        "speed_delta_burger": observed(-2.0, confidence=0.9),
    }))
    assert updated.speed_deltas == {"burger": -2.0}
    assert updated.speed_delta_confidence == {"burger": 0.9}


def test_customer_upgrade_recommendation_respects_verified_ceiling():
    state = ShopState().apply(ShopObservation(fields={"max_customers": observed(3)}))
    at_ceiling = recommend_upgrade(state, observed_concurrent_customers=3, max_customers_ceiling=3)
    assert at_ceiling.action == "hold"
    assert "ceiling" in at_ceiling.reason
    below_ceiling = recommend_upgrade(state, observed_concurrent_customers=3, max_customers_ceiling=4)
    assert below_ceiling.action == "increase_customer_capacity"


def test_shop_state_load_rejects_non_object_and_invalid_field_types(tmp_path):
    path = tmp_path / "shop.json"
    for payload in ("[]", "null", "42", '"text"', '{"station_capacity":[]}',
                    '{"round_seconds":{"confidence":"invalid"}}'):
        path.write_text(payload, encoding="utf-8")
        assert ShopState.load(path) == ShopState(), payload

