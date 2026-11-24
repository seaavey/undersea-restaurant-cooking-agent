"""A served customer's departure exemption must be spent exactly once.

`_track_customer_exits` skips counting a customer as abandoned when it is the one
just served - serving makes the card vanish, and that is not a walk-out. The
exemption is keyed by customer id. If it is never cleared, a later customer that
reuses the same id is silently exempted too, so a real abandonment goes
uncounted. These tests drive the real method with a minimal stub.
"""

from __future__ import annotations

from types import SimpleNamespace

from core.state_machine import CookingAgent


def _machine(customer_ids: list[str], served: str | None) -> CookingAgent:
    m = CookingAgent.__new__(CookingAgent)          # no capture/detector needed
    m.abandoned = []
    m.metrics = {"abandoned": 0, "frames": 1}
    m.entry_status = "entry_confirmed"
    m.clock = SimpleNamespace(now=lambda: 1.0)
    m.log = lambda *a, **k: None
    m._last_served_customers = {served} if served else set()
    m.observation = SimpleNamespace(customers=[SimpleNamespace(id=c) for c in customer_ids],
                                    stations=[])
    m._seen_customers = {"slot_0", "slot_1"}
    return m


def test_served_customer_is_not_counted_as_abandoned():
    m = _machine(["slot_1"], served="slot_0")
    m._track_customer_exits()
    assert m.abandoned == []
    assert m.metrics["abandoned"] == 0


def test_served_exemption_is_cleared_after_the_departure_is_seen():
    """The id is not exempt forever: a reused id must count as abandoned."""
    m = _machine(["slot_1"], served="slot_0")
    m._track_customer_exits()
    assert m._last_served_customers == set(), "the exemption must be spent"

    # A new customer appears in the slot the served one occupied, then leaves
    # without being served. That departure is a real abandonment.
    m.observation = SimpleNamespace(customers=[SimpleNamespace(id="slot_0")], stations=[])
    m._seen_customers = {"slot_0", "slot_1"}
    m._track_customer_exits()
    assert [a["customer"] for a in m.abandoned] == ["slot_1"]

    m.observation = SimpleNamespace(customers=[], stations=[])
    m._seen_customers = {"slot_0"}
    m._track_customer_exits()
    assert [a["customer"] for a in m.abandoned] == ["slot_1", "slot_0"]
    assert m.metrics["abandoned"] == 2


def test_exemption_is_cleared_when_the_frame_stops_showing_gameplay():
    """A screen-class reset also spends the exemption.

    When the frame stops looking like gameplay (entry page, round-end overlay,
    loading) the seen-customer baseline is discarded because we cannot tell who
    left. The served-customer exemption must go with it, otherwise it survives to
    exempt a reused id on the next gameplay frame.
    """
    m = _machine(["slot_0", "slot_1"], served="slot_0")
    # No cards and no stations, and not marked as confirmed gameplay.
    m.entry_status = "pending"
    m.observation = SimpleNamespace(customers=[], stations=[])
    m._track_customer_exits()
    assert m.abandoned == [], "a screen-class change must not count departures"
    assert m._last_served_customers == set(), "the exemption must not survive the reset"


def test_unserved_departure_is_counted():
    m = _machine(["slot_0"], served=None)
    m._track_customer_exits()
    assert [a["customer"] for a in m.abandoned] == ["slot_1"]
    assert m.metrics["abandoned"] == 1
