# Undersea Restaurant 2026 — evidence-driven gameplay knowledge

This page separates **research** from **executable gameplay knowledge**.

## Start here

- Structured research:
  [`assets/knowledge/undersea_restaurant_2026.yaml`](../../assets/knowledge/undersea_restaurant_2026.yaml).
- Local calibration and known gaps:
  [09-roadmap-and-gaps.md](09-roadmap-and-gaps.md).
- Existing recipes: `assets/recipes/`, which must remain `validated: false`
  until a recorded end-to-end demonstration is verified.
- Device reference: `assets/profiles/itel_p661n_1612x720.yaml`; the default
  profile is deliberately uncalibrated.

The YAML is **research-only** and must not be imported by the live planner to
trigger gestures or enable a recipe. Distinguish:

| Evidence       | Meaning                                              | Permitted immediate use                                       |
| -------------- | ---------------------------------------------------- | ------------------------------------------------------------- |
| LOCAL_REPO     | Observed from saved screenshots on the actual device | Regression tests; positioning clues, not necessarily gestures |
| GUIDE_2026     | Guide for the 2026 returning event                   | Hypotheses, priors for capture plans                          |
| COMMUNITY_2026 | Reports from current-event players                   | Hypotheses requiring local validation                         |
| COMMUNITY_2025 | Reports from the earlier event                       | Low-confidence hypotheses                                     |
| UNVERIFIED     | No adequate direct gameplay evidence                 | **No live actions**                                           |

Public sources are linked in the structured YAML. External values are not
guaranteed for the user's current account, upgrades, or event revision.

## Known dishes, reported values and machines

| Canonical dish | Reported base value | Reported machine family | Local recipe validated? |
| -------------- | ------------------: | ----------------------- | ----------------------- |
| burger         |                  30 | grill + assembly        | No                      |
| soda           |                   5 | dispenser               | No                      |
| icecream       |                  10 | soft-serve              | No                      |
| pizza (Piza)   |                  45 | oven                    | No                      |
| fries          |                  15 | fryer                   | No                      |
| chicken        |                  20 | fryer                   | No                      |

Values come from external guides. **Prioritize rewards displayed on actual order
cards** over base-value assumptions. No station/gesture association is yet
sufficient to authorize cooking.

## Findings and changes needed

### 1. Serving is likely a drag, not a tap

Players report dragging finished food to a customer rather than tapping the
customer. This is **not yet verified locally**.
`ActionExecutor.execute(SERVE_CUSTOMER)` currently resolves a customer point and
sends `controller.tap`; do not treat a successful global screenshot diff as a
successful serve.

**Capture plan:** record one manually served order with source food, drag
direction, destination, and before/after card state. Add a replay fixture where
a rejected drag leaves the card unchanged.

### 2. Customer cards may contain multiple items or quantities

Community reports repeated pizza icons and orders requiring more than one item.
`OrderSlot.item` is a single field; `quantity` exists but may not capture mixed
orders. Proposed future model:

```yaml
card_id: observed_unique_id
items:
  - food: pizza
    quantity: 2
    remaining: 2
rush_bonus_pct: null
urgency_ratio: 0.25
```

Do not infer two orders from two nearby cards without a validated
customer-to-card mapping. Use a real multi-item screenshot before implementing a
new OCR/template parser.

### 3. Multiple capacity-dependent station slots

Guides report two fryer baskets, four grill positions, and upgradeable oven
capacity (possibly 1–3 slots). **These are not locally verified slot counts**.
Only schedule slots whose existence and unlocked status have been observed.
Avoid `_idle_station()` selecting the first arbitrary idle station without
matching the validated recipe.

### 4. Rush + ingredient shortage + urgent cards

- **Rush:** the local screenshot shows `Tergesa 10%` but the reward multiplier
  is externally reported; do not interpret 10% as extra time.
- **Shortage:** `Bahan tidak tersedia: Bawang Bombai` is recorded locally. Teach
  detection and a bounded retry/backoff; no implicit substitute.
- **Card meter:** measured 0.953 → 0.722 → 0.491 → 0.254. Its relationship to
  remaining seconds is **unknown**; use as a relative urgency estimate only.
- **Coin scores on cards:** points/rewards, not countdown numbers.

### 5. Runtime performance

`adb exec-out screencap -p` measured about 1.3 FPS on the project device.
Prototype low-latency video capture and **benchmark end-to-end** latency before
changing the backend. A high loop tick rate does not guarantee high real capture
FPS.

## One-recipe proof checklist

1. Record a full manual preparation and serve of exactly one selected dish.
2. Label every input gesture and frame with actual device resolution.
3. Confirm stock availability and unlocked cooking slot.
4. Extract ingredients and steps from evidence only; write a draft
   `validated: false` recipe.
5. Replay the recording, confirming each state transition and customer card
   quantity change.
6. Compare total duration, wrong-action rate and served count against manual
   ground truth.
7. Set `validated: true` **only after** acceptance checks pass, with provenance
   traceable to the recording.

## Integration order

1. Add offline tests for gestures, per-card quantities, multi-slot capacity and
   actual serve confirmation.
2. Implement candidate-action identity and action-specific verification; avoid
   relying on whole-screen changes.
3. Add safe semantic drag and per-recipe step tracking only with calibrated
   sources and destinations.
4. Validate a single complete dish before enabling parallel order scheduling.
5. Keep Jev optional; `DecisionEngine` and `JevClient` must agree on candidate
   IDs, and the provider-specific System One API contract needs integration
   tests.

### CLI/documentation discrepancies to fix separately

`assets/recipes/example_burger.yaml` refers to `python main.py record --manual`,
`tools/demonstrate.py`, and `tools/validate_recipes.py`. These commands/tools do
not exist in the current tree. Do not send users to nonexistent commands.

## Boundaries

No root, anti-cheat bypass, game memory editing, network manipulation, account
purchases, or auto-spending event tickets. Keep `dry_run: true` until explicit
user-directed testing. Unofficial game automation can violate game terms and
risk account sanctions.
