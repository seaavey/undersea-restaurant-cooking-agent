"""Jev / OpenJev decision provider adapter.

Two text providers (OpenCode `jev-1.13-free`, Codiv `openjev-latest`) plus an
optional visual model (`clef-flash-1.0`) for ambiguous frames.

Hard rules enforced here, not by trust:
* only actions in `ALLOWED_ACTIONS` and present in the offered choice list
  are accepted;
* the model can never emit coordinates or free-form gestures;
* any transport error / timeout / bad JSON falls back to the deterministic
  scheduler (`DecisionEngine.arbitrate`);
* request budget: rate limiter + minimum spacing + response cache keyed by a
  state digest, so the API is never hit per frame.
*
* Choice contract: candidate ids are unique, non-empty strings. The model returns
  one offered candidate id as `choice`; the client accepts only that id, and
  the engine executes the corresponding candidate's declared action.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .presentation import build_state_view
from .timing import Clock, RateLimiter

ALLOWED_ACTIONS = {
    "COLLECT_READY_ITEM",
    "START_COOKING",
    "ASSEMBLE_ORDER",
    "SERVE_CUSTOMER",
    "WAIT",
    "REOBSERVE",
}

# Ambiguity classes worth an LLM round-trip. Everything else is deterministic.
AMBIGUOUS = {"choose_serve_target", "choose_station", "order_priority", "recover"}

SYSTEM_PROMPT = (
    "You are the decision arbiter for a cooking minigame automation agent. "
    "You receive the current game state and a list of legal actions. "
    "Choose exactly one candidate `id` from the list. Return that id unchanged as `choice`. "
    "Never invent ids, never answer with coordinates, never explain more than one short sentence. "
    'Answer with strict JSON: {"choice": "<CANDIDATE_ID>", "reason": "<short>"}.'
)


class JevError(RuntimeError):
    pass


@dataclass
class JevResponse:
    choice: str
    reason: str
    raw: str = ""
    provider: str = ""
    model: str = ""
    latency: float = 0.0
    cached: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "choice": self.choice,
            "reason": self.reason,
            "provider": self.provider,
            "model": self.model,
            "latency": round(self.latency, 3),
            "cached": self.cached,
        }


@dataclass
class JevConfig:
    enabled: bool = False
    provider: str = "opencode"
    timeout_seconds: float = 8.0
    max_requests_per_minute: int = 6
    min_seconds_between_requests: float = 4.0
    cache_ttl_seconds: float = 6.0
    confidence_floor: float = 0.6
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)
    temperature: float = 0.0
    max_tokens: int = 120

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "JevConfig":
        if not cfg:
            return cls()
        providers = dict(cfg.get("providers") or {})
        return cls(
            enabled=bool(cfg.get("enabled", False)),
            provider=str(cfg.get("provider", "opencode")),
            timeout_seconds=float(cfg.get("timeout_seconds", 8.0)),
            max_requests_per_minute=int(cfg.get("max_requests_per_minute", 6)),
            min_seconds_between_requests=float(cfg.get("min_seconds_between_requests", 4.0)),
            cache_ttl_seconds=float(cfg.get("cache_ttl_seconds", 6.0)),
            confidence_floor=float(cfg.get("confidence_floor", 0.6)),
            providers=providers,
            temperature=float(cfg.get("temperature", 0.0)),
            max_tokens=int(cfg.get("max_tokens", 120)),
        )

    def provider_conf(self, name: str | None = None) -> dict[str, Any]:
        return dict(self.providers.get(name or self.provider) or {})


def _extract_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    text = text.strip()
    for candidate in (text, text[text.find("{"): text.rfind("}") + 1] if "{" in text else ""):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    m = re.search(r"choice\"?\s*[:=]\s*\"?([A-Z_]+)", text)
    if m:
        return {"choice": m.group(1), "reason": "regex fallback"}
    return None


class JevClient:
    """Thin HTTP client. `transport` is injectable for tests."""

    def __init__(self, config: JevConfig, clock: Clock | None = None,
                 transport=None, api_keys: dict[str, str] | None = None):
        self.config = config
        self.clock = clock or Clock()
        self.transport = transport or self._http_transport
        self.keys = api_keys or {}
        self.limiter = RateLimiter(max_calls=config.max_requests_per_minute, period=60.0, clock=self.clock)
        self._last_call: float | None = None
        self._cache: dict[str, tuple[float, JevResponse]] = {}
        self.failures = 0
        self.calls = 0

    # ----------------------------------------------------------- transport
    def _api_key(self, provider_name: str, conf: dict[str, Any]) -> str:
        if provider_name in self.keys:
            return self.keys[provider_name]
        env = conf.get("api_key_env") or ""
        return os.environ.get(env, "") if env else ""

    def _http_transport(self, url: str, payload: dict[str, Any], headers: dict[str, str],
                        timeout: float) -> str:
        body = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise JevError(f"HTTP {exc.code} from {url}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise JevError(f"network error to {url}: {exc.reason}") from exc

    # ---------------------------------------------------------------- budget
    def can_call(self) -> bool:
        if not self.config.enabled:
            return False
        now = self.clock.now()
        if self._last_call is not None and (now - self._last_call) < self.config.min_seconds_between_requests:
            return False
        if not self.limiter.allow():
            return False
        return True

    def _digest(self, state: dict[str, Any], question: dict[str, Any]) -> str:
        blob = json.dumps({"s": state, "q": question}, sort_keys=True, default=str)
        import hashlib

        return hashlib.blake2b(blob.encode(), digest_size=10).hexdigest()

    # ------------------------------------------------------------------ call
    def decide(self, state: dict[str, Any], question: dict[str, Any],
               provider: str | None = None, visual: bool = False) -> JevResponse:
        provider = provider or ("codiv-visual" if visual else self.config.provider)
        offered = {str(c.get("id", "")).strip() for c in question.get("candidates", [])}
        offered.discard("")
        if not offered:
            raise JevError("question has no candidate ids")
        digest = self._digest(state, question) + provider
        cached = self._cache.get(digest)
        now = self.clock.now()
        if cached and (now - cached[0]) < self.config.cache_ttl_seconds:
            resp = cached[1]
            return JevResponse(choice=resp.choice, reason=resp.reason, raw=resp.raw,
                               provider=resp.provider, model=resp.model, latency=0.0, cached=True)
        if not self.config.enabled:
            raise JevError("jev disabled in config")
        if not self.can_call():
            raise JevError("rate limited: minimum spacing or per-minute budget exhausted")

        conf = self.config.provider_conf(provider)
        if not conf:
            raise JevError(f"unknown provider {provider!r}")
        url = str(conf.get("base_url") or "")
        model = str(conf.get("model") or "")
        if not url or not model:
            raise JevError(f"provider {provider!r} missing base_url/model")
        key = self._api_key(provider, conf)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps({"state": state, "question": question}, default=str)},
        ]
        payload = {
            "model": model,
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "response_format": {"type": "json_object"},
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        start = time.monotonic()
        self.calls += 1
        self._last_call = self.clock.now()
        try:
            raw = self.transport(url, payload, headers, self.config.timeout_seconds)
        except JevError:
            self.failures += 1
            raise
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            raise JevError(f"transport failure: {exc}") from exc
        latency = time.monotonic() - start
        text = _extract_text(raw)
        parsed = _extract_json(text)
        if not parsed:
            self.failures += 1
            raise JevError(f"unparseable response: {text[:200]!r}")
        choice = str(parsed.get("choice") or "").strip()
        if choice not in offered:
            raise JevError(f"model chose unoffered candidate id {choice!r}")
        resp = JevResponse(choice=choice, reason=str(parsed.get("reason", ""))[:200], raw=text,
                           provider=provider, model=model, latency=latency)
        self._cache[digest] = (self.clock.now(), resp)
        return resp

    def reset_cache(self) -> None:
        self._cache.clear()


def _extract_text(raw: str) -> str:
    """Normalise OpenAI-style, Anthropic-style and bare JSON answers."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(data, str):
        return data
    if not isinstance(data, dict):
        return raw
    for key in ("output_text", "text", "response", "content"):
        val = data.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, list):
            parts = []
            for item in val:
                if isinstance(item, dict):
                    parts.append(str(item.get("text") or item.get("content") or ""))
                else:
                    parts.append(str(item))
            if any(parts):
                return " ".join(parts)
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message") or {}
            if isinstance(msg, dict) and msg.get("content"):
                return str(msg["content"])
            if first.get("text"):
                return str(first["text"])
    return raw


def build_question(observation, ambiguity: str, candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """Question payload with explicit, discrete choices. No coordinates.

    Candidate `id` is the single answer token. Ids are made unique here (with a
    stable `#2` suffix) and `DecisionEngine` resolves the answer by the same id,
    so the client and the engine cannot disagree about what was offered.
    """
    ids: set[str] = set()
    offered = []
    for c in candidates:
        if c.get("action") not in ALLOWED_ACTIONS:
            continue
        # Stable suffixes keep duplicate or empty source identifiers selectable.
        base = str(c.get("id", "")).strip() or "candidate"
        candidate_id = base
        suffix = 2
        while candidate_id in ids:
            candidate_id = f"{base}#{suffix}"
            suffix += 1
        ids.add(candidate_id)
        offered.append({"action": c["action"], "id": candidate_id, "why": c.get("why", "")})
    return {
        "ambiguity": ambiguity,
        "instructions": "Pick exactly one candidate id from candidates and return it unchanged as choice.",
        "candidates": offered,
    }


def state_for_jev(observation, session_remaining: float | None = None) -> dict[str, Any]:
    return build_state_view(observation, session_remaining=session_remaining)
