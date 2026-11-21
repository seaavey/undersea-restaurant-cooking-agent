"""Presentation helpers: compact, model-friendly state views.

Kept separate so both the Jev client and the debug preview describe state the
same way (and so tests can assert on one canonical shape).
"""

from __future__ import annotations

from typing import Any


def build_state_view(observation, session_remaining: float | None = None) -> dict[str, Any]:
    """Spec-shaped state dict: small, no coordinates, no raw detections."""
    if observation is None:
        return {"remaining_seconds": session_remaining, "customers": [], "stations": {},
                "ready_items": []}
    stations: dict[str, str] = {}
    products: dict[str, str | None] = {}
    progress: dict[str, float] = {}
    for st in observation.stations:
        stations[st.id] = st.state if st.progress_confidence >= 0.5 else "unknown"
        products[st.id] = st.product
        progress[st.id] = round(st.progress, 2)
    customers = []
    for c in observation.customers:
        customers.append({
            "id": c.id,
            "order": c.item,
            "quantity": c.quantity,
            "confidence": round(c.order_confidence, 2),
        })
    return {
        "remaining_seconds": None if session_remaining is None else round(session_remaining, 1),
        "customers": customers,
        "stations": stations,
        "products": {k: v for k, v in products.items() if v},
        "progress": progress,
        "ready_items": list(observation.ready_items),
        "inventory": list(observation.inventory),
        "warnings": list(observation.warnings),
    }


def describe_action(action) -> str:
    if action is None:
        return "-"
    bits = [action.type]
    for attr in ("station", "customer", "item"):
        val = getattr(action, attr, None)
        if val:
            bits.append(str(val))
    return " ".join(bits)


def overlay_lines(observation, decision: dict[str, Any] | None = None) -> list[str]:
    lines = ["MLBB Cooking Agent — debug"]
    if observation is not None:
        lines.append(f"frame {observation.frame_index}  {observation.width}x{observation.height}")
        lines.append(f"customers: {len(observation.customers)}  stations: {len(observation.stations)}")
        for c in observation.customers[:6]:
            lines.append(f"  {c.id}: {c.item or '?'} x{c.quantity} ({c.order_confidence:.2f})")
        for s in observation.stations[:6]:
            lines.append(f"  {s.id}: {s.state} {s.progress:.0%} ({s.progress_confidence:.2f})")
    if decision:
        lines.append(f"decide: {decision.get('action', {}).get('type', '-')} "
                     f"[{decision.get('action', {}).get('reason', '-')}]")
        if decision.get("source"):
            lines.append(f"source: {decision['source']}")
    return lines
