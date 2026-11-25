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

import base64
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

ALLOWED_SCREEN_CLASSES = {
    "LOBBY",
    "POPUP",
    "INVITE_POPUP",
    "EVENT_MENU",
    "UNDERSEA_RESTAURANT",
    "GAMEPLAY",
    "ROUND_END",
    "LOADING",
    "OTHER",
}

ALLOWED_DIAGNOSTIC_ACTIONS = {
    "WAIT",
    "CLOSE_POPUP",
    "DECLINE_INVITE",
    "CONFIRM_ROUND_END",
    "STOP",
}

SYSTEM_PROMPT = (
    "You are the decision arbiter for a cooking minigame automation agent. "
    "You receive the current game state and a list of legal actions. "
    "Choose exactly one candidate `id` from the list. Return that id unchanged as `choice`. "
    "Never invent ids, never answer with coordinates, never explain more than one short sentence. "
    'Answer with strict JSON: {"choice": "<CANDIDATE_ID>", "reason": "<short>"}.'
)

VISUAL_SYSTEM_PROMPT = (
    "You are a read-only visual diagnostic advisor for an Android game automation agent. "
    "Inspect the screenshot and signal confidences. Classify the screen into exactly one of: "
    "LOBBY, POPUP, INVITE_POPUP, EVENT_MENU, UNDERSEA_RESTAURANT, GAMEPLAY, ROUND_END, LOADING, OTHER. "
    "Pick recommended_safe_action from: WAIT, CLOSE_POPUP, DECLINE_INVITE, CONFIRM_ROUND_END, STOP. "
    "Never emit pixel coordinates. Answer with strict JSON only: "
    '{"screen_class": "<CLASS>", "summary": "<short>", "recommended_safe_action": "<ACTION>", "reason": "<short>"}.'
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
    confidence: float | None = None
    probabilities: dict[str, float] | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "choice": self.choice,
            "reason": self.reason,
            "provider": self.provider,
            "model": self.model,
            "latency": round(self.latency, 3),
            "cached": self.cached,
        }
        if self.confidence is not None:
            out["confidence"] = round(float(self.confidence), 4)
        if self.probabilities is not None:
            out["probabilities"] = {str(k): round(float(v), 4)
                                    for k, v in self.probabilities.items()}
        return out


@dataclass
class ScreenDiagnosis:
    screen_class: str
    summary: str = ""
    recommended_safe_action: str = "STOP"
    reason: str = ""
    provider: str = ""
    model: str = ""
    latency: float = 0.0
    raw: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "screen_class": self.screen_class,
            "summary": self.summary,
            "recommended_safe_action": self.recommended_safe_action,
            "reason": self.reason,
            "provider": self.provider,
            "model": self.model,
            "latency": round(self.latency, 3),
        }


@dataclass
class JevConfig:
    enabled: bool = False
    provider: str = "opencode"
    visual_provider: str = "codiv-visual"
    timeout_seconds: float = 8.0
    max_requests_per_minute: int = 6
    min_seconds_between_requests: float = 4.0
    cache_ttl_seconds: float = 6.0
    #: Hard cap on retained cache entries. The TTL decides when an entry may no
    #: longer be *used*; this decides how many may be *stored*. Without it the
    #: cache grew for the whole session (one JevResponse per distinct state
    #: digest, including the raw model text) and nothing ever evicted.
    cache_max_entries: int = 128
    #: Worst time a caller will wait for an advisor answer on the fast path.
    #: The deterministic scheduler is authoritative, so waiting is always paid
    #: against the round's remaining time; measured calls sit at p50 1.47 s /
    #: max 1.72 s, so a deadline inside that band returns "no advice yet".
    advisor_deadline_seconds: float = 0.0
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
            visual_provider=str(cfg.get("visual_provider", "codiv-visual")),
            timeout_seconds=float(cfg.get("timeout_seconds", 8.0)),
            max_requests_per_minute=int(cfg.get("max_requests_per_minute", 6)),
            min_seconds_between_requests=float(cfg.get("min_seconds_between_requests", 4.0)),
            cache_ttl_seconds=float(cfg.get("cache_ttl_seconds", 6.0)),
            cache_max_entries=max(1, int(cfg.get("cache_max_entries", 128))),
            advisor_deadline_seconds=max(0.0, float(cfg.get("advisor_deadline_seconds", 0.0))),
            confidence_floor=float(cfg.get("confidence_floor", 0.6)),
            providers=providers,
            temperature=float(cfg.get("temperature", 0.0)),
            max_tokens=int(cfg.get("max_tokens", 120)),
        )

    def provider_conf(self, name: str | None = None) -> dict[str, Any]:
        return dict(self.providers.get(name or self.provider) or {})


def _encode_jpeg_data_url(png_bytes: bytes, max_width: int = 960, quality: int = 75) -> str:
    import cv2
    import numpy as np

    buf = np.frombuffer(png_bytes, dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        raise JevError("cannot decode screenshot for visual diagnosis")
    h, w = img.shape[:2]
    if w > max_width > 0:
        scale = max_width / float(w)
        img = cv2.resize(img, (max_width, max(1, int(round(h * scale)))),
                         interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise JevError("failed to JPEG-encode screenshot")
    b64 = base64.b64encode(encoded.tobytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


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


def _is_systemone(url: str, conf: dict[str, Any]) -> bool:
    return conf.get("protocol") == "systemone" or url.rstrip("/").endswith("/systemone")


def _parse_systemone_choice(raw: str, key: str = "decision") -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    answers = data.get("answers")
    if not isinstance(answers, dict):
        return None
    ans = answers.get(key)
    if not isinstance(ans, dict) or "choice" not in ans:
        ans = next((v for v in answers.values() if isinstance(v, dict) and "choice" in v), None)
    if not isinstance(ans, dict) or "choice" not in ans:
        return None
    conf_val = ans.get("confidence")
    probs = ans.get("probabilities") if isinstance(ans.get("probabilities"), dict) else None
    reason = f"systemone conf={float(conf_val):.3f}" if conf_val is not None else "systemone"
    return {
        "choice": ans["choice"],
        "confidence": float(conf_val) if conf_val is not None else None,
        "probabilities": probs,
        "reason": reason,
    }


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
        #: digest -> (stored_at, response). Bounded by `cache_max_entries`;
        #: see `_store_cache`.
        self._cache: dict[str, tuple[float, JevResponse]] = {}
        self.cache_hits = 0
        self.cache_evictions = 0
        self.failures = 0
        self.calls = 0

    # -------------------------------------------------------------- caching
    def _store_cache(self, digest: str, resp: JevResponse, now: float) -> None:
        """Store one response, evicting expired entries then the oldest ones.

        Two bounds, for two different reasons:

        * TTL — an entry older than `cache_ttl_seconds` is no longer a usable
          answer about the current screen, so it is dropped rather than kept.
        * size — a long session sees many distinct digests; retaining one
          response (plus the raw model text) per digest forever is a leak, not a
          cache. Eviction is by oldest store time, i.e. the least likely to still
          be inside its TTL.
        """
        ttl = self.config.cache_ttl_seconds
        if ttl > 0:
            for key in [k for k, (ts, _) in self._cache.items() if now - ts >= ttl]:
                del self._cache[key]
        self._cache[digest] = (now, resp)
        limit = self.config.cache_max_entries
        while len(self._cache) > limit:
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            del self._cache[oldest]
            self.cache_evictions += 1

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
            self.cache_hits += 1
            return JevResponse(choice=resp.choice, reason=resp.reason, raw=resp.raw,
                               provider=resp.provider, model=resp.model, latency=0.0, cached=True,
                               confidence=resp.confidence, probabilities=resp.probabilities)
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

        use_systemone = _is_systemone(url, conf)
        if use_systemone:
            criteria = {
                str(c["id"]).strip(): f"{c.get('action', '')}: {c.get('why', '')}".strip(": ")
                for c in question.get("candidates", [])
                if str(c.get("id", "")).strip()
            }
            payload = {
                "model": model,
                "state": state,
                "questions": {
                    "decision": {
                        "type": "choice",
                        "instructions": str(question.get("instructions") or SYSTEM_PROMPT),
                        "criteria": criteria,
                    }
                },
            }
        else:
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
        if use_systemone:
            parsed = _parse_systemone_choice(raw)
            text = raw if parsed is not None else _extract_text(raw)
            if parsed is None:
                parsed = _extract_json(text)
        else:
            text = _extract_text(raw)
            parsed = _extract_json(text)
        if not parsed:
            self.failures += 1
            raise JevError(f"unparseable response: {text[:200]!r}")
        choice = str(parsed.get("choice") or "").strip()
        if choice not in offered:
            raise JevError(f"model chose unoffered candidate id {choice!r}")
        raw_conf = parsed.get("confidence")
        conf_num = float(raw_conf) if isinstance(raw_conf, (int, float)) else None
        raw_probs = parsed.get("probabilities")
        probs = ({str(k): float(v) for k, v in raw_probs.items() if isinstance(v, (int, float))}
                 if isinstance(raw_probs, dict) else None)
        resp = JevResponse(choice=choice, reason=str(parsed.get("reason", ""))[:200], raw=text,
                           provider=provider, model=model, latency=latency,
                           confidence=conf_num, probabilities=probs)
        self._store_cache(digest, resp, self.clock.now())
        return resp

    def diagnose_screen(self, png_bytes: bytes, signals: dict[str, float] | None = None,
                        provider: str | None = None) -> ScreenDiagnosis:
        """Read-only multimodal screen classification when templates report UNKNOWN."""
        if not self.config.enabled:
            raise JevError("jev disabled in config")
        if not self.can_call():
            raise JevError("rate limited: minimum spacing or per-minute budget exhausted")

        prov = provider or self.config.visual_provider
        conf = self.config.provider_conf(prov)
        if not conf:
            raise JevError(f"unknown provider {prov!r}")
        url = str(conf.get("base_url") or "")
        model = str(conf.get("model") or "")
        if not url or not model:
            raise JevError(f"provider {prov!r} missing base_url/model")
        key = self._api_key(prov, conf)
        if not key:
            env = str(conf.get("api_key_env") or "")
            raise JevError(f"missing API key for provider {prov!r} (env {env or 'unset'})")

        data_url = _encode_jpeg_data_url(png_bytes)
        user_meta = json.dumps({
            "signals": signals or {},
            "allowed_classes": sorted(ALLOWED_SCREEN_CLASSES),
            "allowed_actions": sorted(ALLOWED_DIAGNOSTIC_ACTIONS),
        }, sort_keys=True)
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": VISUAL_SYSTEM_PROMPT},
                {"role": "user", "content": [
                    {"type": "text", "text": user_meta},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ]},
            ],
            "temperature": self.config.temperature,
            "max_tokens": max(self.config.max_tokens, 160),
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {key}",
        }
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
            raise JevError(f"unparseable visual response: {text[:200]!r}")

        raw_cls = str(parsed.get("screen_class") or "").strip().upper()
        screen_class = raw_cls if raw_cls in ALLOWED_SCREEN_CLASSES else "OTHER"
        raw_act = str(parsed.get("recommended_safe_action") or "").strip().upper()
        safe_action = raw_act if raw_act in ALLOWED_DIAGNOSTIC_ACTIONS else "STOP"
        return ScreenDiagnosis(
            screen_class=screen_class,
            summary=str(parsed.get("summary") or "")[:200],
            recommended_safe_action=safe_action,
            reason=str(parsed.get("reason") or "")[:200],
            provider=prov,
            model=model,
            latency=latency,
            raw=text,
        )

    def healthcheck(self, provider: str | None = None, ping: bool = False) -> dict[str, Any]:
        """Inspect Jev provider configuration and optionally ping it without ever exposing keys."""
        prov = provider or self.config.provider
        conf = self.config.provider_conf(prov)
        key = self._api_key(prov, conf) if conf else ""
        env_name = str(conf.get("api_key_env") or "")
        is_visual = bool(conf.get("visual", False))
        report: dict[str, Any] = {
            "enabled": bool(self.config.enabled),
            "provider": prov,
            "known": bool(conf),
            "model": str(conf.get("model") or ""),
            "base_url": str(conf.get("base_url") or ""),
            "api_key_env": env_name,
            "api_key_present": bool(key),
            "visual": is_visual,
            "ping": None,
        }
        if not ping:
            return report
        if not conf:
            report["ping"] = {"ok": False, "error": f"unknown provider {prov!r}"}
            return report
        if not self.config.enabled:
            report["ping"] = {"ok": False, "error": "jev disabled in config"}
            return report
        if not key:
            report["ping"] = {"ok": False, "error": f"missing API key ({env_name or 'unset'})"}
            return report
        try:
            if is_visual:
                import cv2
                import numpy as np

                ok, buf = cv2.imencode(".png", np.zeros((16, 16, 3), dtype=np.uint8))
                if not ok:
                    raise JevError("failed to encode ping frame")
                diag = self.diagnose_screen(buf.tobytes(), signals={"healthcheck": 1.0}, provider=prov)
                report["ping"] = {"ok": True, "latency": round(diag.latency, 3), "result": diag.as_dict()}
            else:
                resp = self.decide(
                    {"healthcheck": True},
                    {
                        "ambiguity": "recover",
                        "candidates": [
                            {"action": "WAIT", "id": "wait", "why": "healthcheck ping"},
                            {"action": "REOBSERVE", "id": "reobserve", "why": "healthcheck ping"},
                        ],
                    },
                    provider=prov,
                )
                report["ping"] = {"ok": True, "latency": round(resp.latency, 3), "result": resp.as_dict()}
        except Exception as exc:  # noqa: BLE001
            report["ping"] = {"ok": False, "error": str(exc)}
        return report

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
