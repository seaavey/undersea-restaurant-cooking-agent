# Shop & upgrade research (2026)

This is a companion to [2026 gameplay knowledge](11-2026-gameplay-knowledge.md),
with structured hypotheses at
[shop upgrades YAML](../../assets/knowledge/shop_upgrades_2026.yaml).

## Key distinction: customer capacity vs station capacity

A **customer** is someone waiting to be served. A **station slot** is an
individual place to cook or prepare food. These are separate limits. The agent
must not use number of visible customers to infer oven capacity or vice versa.

### Reported customer upgrade path

| Shop level | Concurrent customers | Other effect                | Status                              |
| ---------- | -------------------: | --------------------------- | ----------------------------------- |
| Initial    |                    1 | -                           | 2025 reference, must verify in 2026 |
| LV1        |                    2 | +1 compared with initial    | 2025 reference                      |
| LV2        |                    3 | +2 compared with initial    | 2025 reference                      |
| LV3        |                    3 | Waiting/patience +3 seconds | 2025 reference                      |

**Do not sum +1 and +2 into 4 customers.** On the actual 2026 account, verify
the shop card and observed customer count. Public accounts disagree over whether
first-level upgrade has a cost (a 2026 tutorial calls it free); do not hardcode
prices.

### Other reported upgrade families

| Category    | Reported levels/effects                            | Evidence   | Runtime caveat                           |
| ----------- | -------------------------------------------------- | ---------- | ---------------------------------------- |
| Time        | LV1 60 s, LV2 90 s, LV3 120 s                      | 2025 guide | Measure actual round timer               |
| Decoration  | income bonus +5%, +8%, +12% at respective levels   | 2025 guide | Verify whether these replace/stack       |
| Speed       | LV1 burger -1 s, LV2 pizza -1 s, LV3 all food -1 s | 2025 guide | Never subtract seconds without measuring |
| Oven        | 1–3 pizza slots through upgrades                   | 2026 guide | Detect unlocked slots individually       |
| Food unlock | additional dishes unlocked with shop currency      | 2026 guide | Track unavailable/locked food            |
| Marketing   | temporary boost and reported 50 Food Coins refresh | 2026 guide | Display only, never auto-refresh         |

No current-account shop screen was supplied for verifying levels, prices,
currency balances or upgrade effects. Unknown costs remain UNKNOWN in structured
data.

## Agent requirements

1. Add a `ShopObservation` model separate from `GameObservation` and with
   `confidence`, `frame_id` and `verified` per field.
2. Identify which UI is visible: `lobby`, `shop`, `gameplay`, `result`. Never
   treat shop artwork as orders.
3. Read `max_customers` from verified upgrades or observed game cards, not fixed
   value 1 or 3.
4. Track `active_customer_cards`, `remaining_quantities`, and
   `customer_deadline_fill` independently.
5. Track `station_slots` with `locked/idle/busy/ready/unknown` per slot; do not
   dispatch to a locked slot.
6. Measure time and cooking speed empirically; new upgrades invalidate cached
   recipes' duration hints.
7. Allow only read-only shop observation. Any purchase/refresh/spending must be
   excluded from ADB actions.
8. Keep all external claims research-only until confirmed by local device
   screenshots or replay.

## Evidence collection

Ask for clear screenshots of the whole shop, individual
customer/time/decor/speed levels, the food unlocks and machine slot levels. Use
screenshots to calibrate ROIs and create regression fixtures; do not consume a
ticket simply to learn shop information.

## Source provenance

The structured YAML uses `guide_2025`, `guide_2026`, and `local_screenshot`
identifiers. The related 2026 gameplay research wiki provides references and
interpretation. Values above are not independently verified for this user's
current event account.
