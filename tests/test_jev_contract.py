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


def _small_png() -> bytes:
    import cv2
    import numpy as np

    img = np.zeros((32, 48, 3), dtype=np.uint8)
    img[:, :, 1] = 180
    return cv2.imencode(".png", img)[1].tobytes()


def test_diagnose_screen_sends_jpeg_data_url_to_codiv_visual_and_parses_json():
    calls = []

    def transport(url, payload, headers, timeout):
        calls.append((url, payload, headers))
        body = json.dumps({
            "screen_class": "POPUP",
            "summary": "event promo overlay",
            "recommended_safe_action": "CLOSE_POPUP",
            "reason": "close button at top-right",
        })
        return json.dumps({"choices": [{"message": {"content": body}}]})

    cfg = JevConfig(
        enabled=True,
        provider="codiv",
        min_seconds_between_requests=0.0,
        providers={
            "codiv": {"base_url": "https://api.codiv.ai/v1/systemone", "model": "openjev-latest", "api_key_env": "CODIV_API_KEY"},
            "codiv-visual": {"base_url": "https://api.codiv.ai/v1/chat/completions", "model": "clef-flash-1.0", "api_key_env": "CODIV_API_KEY", "visual": True},
        },
    )
    client = JevClient(cfg, transport=transport, api_keys={"codiv-visual": "fake-token"})
    diag = client.diagnose_screen(_small_png(), signals={"nav:event": 0.99})
    assert len(calls) == 1
    url, payload, headers = calls[0]
    assert url == "https://api.codiv.ai/v1/chat/completions"
    assert payload["model"] == "clef-flash-1.0"
    assert headers["Authorization"] == "Bearer fake-token"
    content = payload["messages"][1]["content"]
    img_parts = [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]
    assert img_parts and img_parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert diag.screen_class == "POPUP"
    assert diag.recommended_safe_action == "CLOSE_POPUP"
    assert diag.summary == "event promo overlay"


def test_diagnose_screen_clamps_invalid_screen_class_and_action():
    def transport(url, payload, headers, timeout):
        body = json.dumps({
            "screen_class": "HACK",
            "summary": "weird",
            "recommended_safe_action": "TAP_100_200",
            "reason": "invented",
        })
        return json.dumps({"choices": [{"message": {"content": body}}]})

    cfg = JevConfig(
        enabled=True,
        min_seconds_between_requests=0.0,
        providers={
            "codiv-visual": {"base_url": "https://api.codiv.ai/v1/chat/completions", "model": "clef-flash-1.0", "visual": True},
        },
    )
    client = JevClient(cfg, transport=transport, api_keys={"codiv-visual": "fake-token"})
    diag = client.diagnose_screen(_small_png())
    assert diag.screen_class == "OTHER"
    assert diag.recommended_safe_action == "STOP"


def test_diagnose_screen_refuses_when_disabled_or_missing_key(monkeypatch):
    calls = []
    monkeypatch.delenv("CODIV_API_KEY", raising=False)

    def transport(url, payload, headers, timeout):
        calls.append(url)
        return "{}"

    providers = {
        "codiv-visual": {"base_url": "https://api.codiv.ai/v1/chat/completions", "model": "clef-flash-1.0", "api_key_env": "CODIV_API_KEY", "visual": True},
    }
    disabled = JevClient(JevConfig(enabled=False, providers=providers), transport=transport, api_keys={"codiv-visual": "k"})
    with pytest.raises(JevError):
        disabled.diagnose_screen(_small_png())

    no_key = JevClient(JevConfig(enabled=True, min_seconds_between_requests=0.0, providers=providers), transport=transport)
    with pytest.raises(JevError):
        no_key.diagnose_screen(_small_png())
    assert calls == []


def test_healthcheck_reports_presence_without_ever_leaking_api_key():
    def transport(url, payload, headers, timeout):
        assert "questions" in payload and "state" in payload
        return json.dumps({
            "model": "openjev-0.1",
            "answers": {
                "decision": {
                    "type": "choice",
                    "choice": "wait",
                    "probabilities": {"wait": 0.95, "reobserve": 0.05},
                    "confidence": 0.72,
                }
            },
        })

    secret = "super-secret-codiv-key-999"
    cfg = JevConfig(
        enabled=True,
        provider="codiv",
        min_seconds_between_requests=0.0,
        providers={
            "codiv": {"base_url": "https://api.codiv.ai/v1/systemone", "model": "openjev-latest", "api_key_env": "CODIV_API_KEY"},
        },
    )
    client = JevClient(cfg, transport=transport, api_keys={"codiv": secret})
    report_no_ping = client.healthcheck(provider="codiv", ping=False)
    report_ping = client.healthcheck(provider="codiv", ping=True)
    assert report_no_ping["api_key_present"] is True
    assert report_no_ping["ping"] is None
    assert report_ping["api_key_present"] is True
    assert report_ping["ping"]["ok"] is True
    assert report_ping["ping"]["result"]["confidence"] == 0.72
    assert "super-secret" not in json.dumps(report_no_ping)
    assert "super-secret" not in json.dumps(report_ping)


def test_systemone_provider_sends_state_and_questions_and_parses_answers():
    payloads = []

    def transport(url, payload, headers, timeout):
        payloads.append((url, payload))
        return json.dumps({
            "model": "openjev-0.1",
            "answers": {
                "decision": {
                    "type": "choice",
                    "choice": "customer_2",
                    "probabilities": {"customer_1": 0.1, "customer_2": 0.9, "wait": 0.0},
                    "confidence": 0.85,
                }
            },
        })

    cfg = JevConfig(
        enabled=True,
        provider="codiv",
        min_seconds_between_requests=0.0,
        providers={
            "codiv": {"base_url": "https://api.codiv.ai/v1/systemone", "model": "openjev-latest", "api_key_env": "CODIV_API_KEY"},
        },
    )
    decision = DecisionEngine(JevClient(cfg, transport=transport, api_keys={"codiv": "fake-key"}))
    action = decision.arbitrate(observation(), Action("SERVE_CUSTOMER", customer="customer_1", item="burger"))
    assert action.customer == "customer_2"
    assert len(payloads) == 1
    url, body = payloads[0]
    assert url == "https://api.codiv.ai/v1/systemone"
    assert "messages" not in body
    assert body["model"] == "openjev-latest"
    assert "state" in body
    assert body["questions"]["decision"]["type"] == "choice"
    assert set(body["questions"]["decision"]["criteria"]) == {"customer_1", "customer_2", "wait"}
    assert decision.last_trace.jev["confidence"] == 0.85
