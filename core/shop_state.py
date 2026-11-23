"""Read-only shop observations and verified cooking constraints.

Only local screenshots can supply runtime values. Guide material is retained
as provenance but never promoted into constraints or purchase decisions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROVENANCE = {"local_screenshot", "guide", "unknown"}


@dataclass(frozen=True)
class ObservedField:
    """A value with confidence and evidence provenance."""

    value: Any = None
    confidence: float = 0.0
    source: str = "unknown"
    observed_at: float = 0.0

    def usable(self, floor: float = 0.5) -> bool:
        return self.source == "local_screenshot" and self.confidence >= floor

    def as_dict(self) -> dict[str, Any]:
        return {"value": self.value, "confidence": self.confidence,
                "source": self.source, "observed_at": self.observed_at}


@dataclass(frozen=True)
class Buff:
    """A timed effect as observed; no effect is inferred from guides."""

    name: str
    effect: str
    amount: float
    observed_at: float = 0.0
    expires_at: float | None = None
    confidence: float = 0.0

    def active(self, now: float) -> bool:
        return self.confidence >= 0.5 and (self.expires_at is None or now < self.expires_at)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "effect": self.effect, "amount": self.amount,
                "observed_at": self.observed_at, "expires_at": self.expires_at,
                "confidence": self.confidence}


@dataclass
class ShopObservation:
    """One UI read; deliberately separate from cumulative gameplay state."""

    frame_id: int = 0
    timestamp: float = 0.0
    screen: str = "unknown"
    screen_confidence: float = 0.0
    fields: dict[str, ObservedField] = field(default_factory=dict)
    buffs: list[Buff] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"frame_id": self.frame_id, "timestamp": self.timestamp,
                "screen": self.screen, "screen_confidence": self.screen_confidence,
                "fields": {k: v.as_dict() for k, v in self.fields.items()},
                "buffs": [b.as_dict() for b in self.buffs], "warnings": list(self.warnings)}


@dataclass
class ShopState:
    """Verified shop facts only; applying an observation never triggers actions."""

    max_customers: ObservedField | None = None
    round_seconds: ObservedField | None = None
    income_bonus_pct: ObservedField | None = None
    station_capacity: dict[str, ObservedField] = field(default_factory=dict)
    unlocked_foods: ObservedField | None = None
    food_coins: ObservedField | None = None
    speed_deltas: dict[str, float] = field(default_factory=dict)
    speed_delta_confidence: dict[str, float] = field(default_factory=dict)
    buffs: list[Buff] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"max_customers": _field_dict(self.max_customers),
                "round_seconds": _field_dict(self.round_seconds),
                "income_bonus_pct": _field_dict(self.income_bonus_pct),
                "station_capacity": {k: v.as_dict() for k, v in self.station_capacity.items()},
                "unlocked_foods": _field_dict(self.unlocked_foods),
                "food_coins": _field_dict(self.food_coins),
                "speed_deltas": dict(self.speed_deltas),
                "speed_delta_confidence": dict(self.speed_delta_confidence),
                "buffs": [b.as_dict() for b in self.buffs]}

    def apply(self, observation: ShopObservation) -> ShopState:
        return merge_shop_state(self, observation)

    def active_buffs(self, now: float) -> list[Buff]:
        return [buff for buff in self.buffs if buff.active(now)]

    # ------------------------------------------------------------ persistence
    def save(self, path: str | Path) -> Path:
        """Write the verified state so a later run does not need a shop visit."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.as_dict(), indent=2, sort_keys=True), encoding="utf-8")
        return p

    @classmethod
    def load(cls, path: str | Path) -> "ShopState":
        """Read a saved state; a missing/corrupt file yields an empty state."""
        p = Path(path)
        if not p.exists():
            return cls()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        try:
            return cls.from_dict(data)
        except (TypeError, ValueError, AttributeError):
            return cls()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ShopState":
        def field_of(name: str) -> ObservedField | None:
            raw = data.get(name)
            if not isinstance(raw, dict):
                return None
            return ObservedField(value=raw.get("value"), confidence=float(raw.get("confidence", 0.0)),
                                 source=str(raw.get("source", "unknown")),
                                 observed_at=float(raw.get("observed_at", 0.0)))

        caps = {k: ObservedField(value=v.get("value"), confidence=float(v.get("confidence", 0.0)),
                                 source=str(v.get("source", "unknown")),
                                 observed_at=float(v.get("observed_at", 0.0)))
                for k, v in (data.get("station_capacity") or {}).items() if isinstance(v, dict)}
        buffs = [Buff(name=str(b.get("name", "")), effect=str(b.get("effect", "")),
                      amount=float(b.get("amount", 0.0)),
                      observed_at=float(b.get("observed_at", 0.0)),
                      expires_at=b.get("expires_at"), confidence=float(b.get("confidence", 0.0)))
                 for b in (data.get("buffs") or []) if isinstance(b, dict)]
        return cls(max_customers=field_of("max_customers"), round_seconds=field_of("round_seconds"),
                   income_bonus_pct=field_of("income_bonus_pct"), station_capacity=caps,
                   unlocked_foods=field_of("unlocked_foods"), food_coins=field_of("food_coins"),
                   speed_deltas={k: float(v) for k, v in (data.get("speed_deltas") or {}).items()},
                   speed_delta_confidence={k: float(v) for k, v in (data.get("speed_delta_confidence") or {}).items()},
                   buffs=buffs)


_FIELDS = {"max_customers", "round_seconds", "income_bonus_pct", "unlocked_foods", "food_coins"}


def _field_dict(value: ObservedField | None) -> dict[str, Any] | None:
    return value.as_dict() if value is not None else None


def merge_shop_state(current: ShopState, observation: ShopObservation, floor: float = 0.5) -> ShopState:
    """Merge only local screenshot fields meeting the confidence floor."""
    updates: dict[str, Any] = {}
    for key, value in observation.fields.items():
        if not isinstance(value, ObservedField) or not value.usable(floor):
            continue
        if key in _FIELDS:
            updates[key] = value
        elif key.startswith("station_capacity_"):
            station = key.removeprefix("station_capacity_")
            old = current.station_capacity.get(station)
            if old is not None and old.usable(floor) and value.confidence < old.confidence:
                continue
            stations = dict(updates.get("station_capacity", current.station_capacity))
            stations[station] = value
            updates["station_capacity"] = stations
        elif key.startswith("speed_delta_") and isinstance(value.value, (int, float)):
            food = key.removeprefix("speed_delta_")
            # Legacy saved speed deltas have no confidence metadata; treat as floor.
            old_confidence = current.speed_delta_confidence.get(
                food, floor if food in current.speed_deltas else 0.0)
            if value.confidence < old_confidence:
                continue
            speeds = dict(updates.get("speed_deltas", current.speed_deltas))
            speeds[food] = float(value.value)
            updates["speed_deltas"] = speeds
            confidences = dict(updates.get("speed_delta_confidence", current.speed_delta_confidence))
            confidences[food] = value.confidence
            updates["speed_delta_confidence"] = confidences
    for key in _FIELDS:
        old, new = getattr(current, key), updates.get(key)
        if new is not None and old is not None and old.usable(floor) and new.confidence < old.confidence:
            updates.pop(key)
    return ShopState(**{name: updates.get(name, getattr(current, name)) for name in
                        ("max_customers", "round_seconds", "income_bonus_pct", "station_capacity",
                         "unlocked_foods", "food_coins", "speed_deltas", "speed_delta_confidence")},
                     buffs=list(observation.buffs) if observation.buffs else list(current.buffs))


def detect_shop_screen(engine: Any, img: Any, names: list[str] | None = None) -> tuple[str, float]:
    """Detect a UI screen only via ui:-prefixed templates; never infer by layout."""
    available = engine.library.names()
    candidates = [n for n in (names if names is not None else available)
                  if n.startswith("ui:") and n in available]
    if not candidates:
        return "unknown", 0.0
    hits = engine.detect_any(img, candidates)
    valid = [hit for hit in hits if hit.label.startswith("ui:")]
    if not valid:
        return "unknown", 0.0
    best = max(valid, key=lambda hit: hit.confidence)
    return best.label[3:], float(best.confidence)


@dataclass(frozen=True)
class Recommendation:
    """Non-executable advisory state; never authorizes spending."""

    action: str
    reason: str
    confidence: float = 0.0
    blocked_by: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action, "reason": self.reason,
                "confidence": self.confidence, "blocked_by": self.blocked_by}


def recommend_upgrade(state: ShopState, *, observed_concurrent_customers: int,
                      max_customers_ceiling: int | None = None,
                      station_utilisation: dict[str, float] | None = None) -> Recommendation:
    """Return deterministic evidence status, not a purchase instruction."""
    field_value = state.max_customers
    if field_value is None or not field_value.usable():
        return Recommendation("evidence_blocked", "max_customers is missing or unverified",
                              blocked_by=("max_customers",))
    if observed_concurrent_customers >= int(field_value.value):
        if max_customers_ceiling is not None and int(field_value.value) >= max_customers_ceiling:
            return Recommendation("hold", "customer capacity is already at the verified ceiling",
                                  field_value.confidence)
        return Recommendation("increase_customer_capacity", "observed customers reached verified capacity",
                              field_value.confidence)
    for station, utilisation in sorted((station_utilisation or {}).items()):
        if utilisation >= 0.85:
            return Recommendation("increase_station_capacity", f"high utilisation at {station}",
                                  field_value.confidence, (station,))
    return Recommendation("hold", "verified capacity is not currently saturated", field_value.confidence)


@dataclass(frozen=True)
class CookConstraints:
    """Verified limits consumed by a scheduler; unknown means unrestricted."""

    max_customers: int | None = None
    round_seconds: float | None = None
    station_capacity: dict[str, int] = field(default_factory=dict)
    unlocked_foods: set[str] | None = None
    speed_deltas: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"max_customers": self.max_customers, "round_seconds": self.round_seconds,
                "station_capacity": dict(self.station_capacity),
                "unlocked_foods": None if self.unlocked_foods is None else sorted(self.unlocked_foods),
                "speed_deltas": dict(self.speed_deltas)}


def cook_constraints(state: ShopState, floor: float = 0.5) -> CookConstraints:
    """Expose verified observations only; missing values do not constrain scheduling."""
    def usable(name: str) -> ObservedField | None:
        value = getattr(state, name)
        return value if value is not None and value.usable(floor) else None
    customers, seconds, foods = usable("max_customers"), usable("round_seconds"), usable("unlocked_foods")
    capacities = {k: int(v.value) for k, v in state.station_capacity.items() if v.usable(floor)}
    food_set = set(foods.value) if foods is not None else None
    return CookConstraints(int(customers.value) if customers else None,
                           float(seconds.value) if seconds else None, capacities, food_set,
                           dict(state.speed_deltas))
