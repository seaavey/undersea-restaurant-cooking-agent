import json

import pytest

from core.cooking_scheduler import Action
from core.jev_client import JevClient, JevConfig, JevError, build_question
from core.decision_engine import DecisionEngine
from core.order_detector import GameObservation, OrderItem, OrderSlot
from core.types import Box, Point


def observation():
    customers = [OrderSlot(f"customer_{i}", Box(0, 0, 1, 1), Point(0, 0), [OrderItem("burger")], 0.9, 0.9) for i in (1, 2)]
    return GameObservation(customers=customers, stations=[], ready_items=[])


def make_client(answer, enabled=True, recorder=None):
    def transport(url, payload, headers, timeout):
        if recorder is not None:
            recorder.append(payload)
        if isinstance(answer, Exception):
            raise answer
        body = json.dumps({"choice": answer, "reason": "test"})
        return json.dumps({"choices": [{"message": {"content": body}}]})
    return JevClient(JevConfig(enabled=enabled, min_seconds_between_requests=0,
        providers={"opencode": {"base_url": "fake", "model": "fake"}}), transport=transport)


def test_arbitration_returns_action_for_model_selected_customer_id():
    action = DecisionEngine(make_client("customer_2")).arbitrate(observation(), Action("SERVE_CUSTOMER", customer="customer_1", item="burger"))
    assert action.customer == "customer_2"


def test_unoffered_id_falls_back():
    decision = DecisionEngine(make_client("not-offered"))
    deterministic = Action("SERVE_CUSTOMER", customer="customer_1", item="burger")
    assert decision.arbitrate(observation(), deterministic) is deterministic
    assert decision.last_source == "fallback" and decision.last_trace.fallback_reason


def test_duplicate_candidate_ids_are_made_unique():
    question = build_question(None, "choose_station", [{"action": "START_COOKING", "id": "grill"}, {"action": "START_COOKING", "id": "grill"}, {"action": "WAIT", "id": "wait"}])
    assert [c["id"] for c in question["candidates"]] == ["grill", "grill#2", "wait"]


def test_no_candidates_raises_without_transport():
    calls = []
    with pytest.raises(JevError):
        make_client("x", recorder=calls).decide({}, {"candidates": []})
    assert not calls


def test_disabled_client_returns_deterministic_without_transport():
    calls = []
    decision = DecisionEngine(make_client("customer_2", enabled=False, recorder=calls))
    deterministic = Action("SERVE_CUSTOMER", customer="customer_1", item="burger")
    assert decision.arbitrate(observation(), deterministic) is deterministic
    assert not calls


def test_transport_error_falls_back():
    calls = []
    decision = DecisionEngine(make_client(RuntimeError("offline"), recorder=calls))
    deterministic = Action("SERVE_CUSTOMER", customer="customer_1", item="burger")
    assert decision.arbitrate(observation(), deterministic) is deterministic
    assert decision.last_source == "fallback" and len(calls) == 1


def test_payload_contains_ids_as_offered():
    payloads = []
    decision = DecisionEngine(make_client("customer_2", recorder=payloads))
    decision.arbitrate(observation(), Action("SERVE_CUSTOMER", customer="customer_1", item="burger"))
    user = json.loads(payloads[0]["messages"][1]["content"])
    assert [c["id"] for c in user["question"]["candidates"]] == ["customer_1", "customer_2", "wait"]
