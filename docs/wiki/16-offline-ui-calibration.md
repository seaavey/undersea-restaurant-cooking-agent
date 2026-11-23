# Offline UI calibration evidence

These fixtures are cropped UI anchors, not complete screen templates. They were
extracted from the local screenshots in `logs/mlbb-calibration/` and
deliberately exclude player names, leaderboard scores, balances, and reward
prices where possible. `tests/test_ui_calibration.py` verifies that the anchors
match their source frames through the existing `detect_shop_screen` API. The
match score is template correlation, not a calibrated probability or
generalization measure.

| Screenshot                                         | Visual classification                          | Evidence visible                                                                           | Automated result                                            | Limitation                                                                              |
| -------------------------------------------------- | ---------------------------------------------- | ------------------------------------------------------------------------------------------ | ----------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| `initial.png`, `restaurant_hub2.png`               | Main MLBB lobby                                | Event and Toko navigation controls                                                         | `main_lobby_event_nav` anchor; source matches 0.9999/0.9966 | Crop identifies lobby navigation, not the full lobby                                    |
| `event.png`, `current.png`, `restaurant.png`       | Event reward/landing page (not Restaurant hub) | Selected “Toko Event Pesta Bawah Laut,” Aamon reward art/prices, event balance, task cards | `unknown`                                                   | No unique screen anchor; filename is not evidence                                       |
| `shop.png`                                         | General Event Reward Shop                      | Reward items/prices, “Toko Event” and “Riwayat”                                            | `unknown`                                                   | It is not the Restaurant Upgrade Shop; no discriminative `ui:` anchor in current frames |
| `restaurant_menu.png`, `after_back.png`, `hub.png` | Undersea Restaurant hub                        | Restaurant title, Quest, Manager, Tingkatkan and Mulai controls                            | `restaurant_hub` anchor; matches 0.9999/0.9988/0.9983       | Upgrade panel is not open; no upgrade levels/capacities read                            |
| `manager.png`                                      | Leaderboard popup                              | Peringkat title and ranking tabs                                                           | `leaderboard` anchor; source match 1.0000                   | Partner 5/5 and score 6,713 are not restaurant capacity or upgrade level                |
| `quest.png`                                        | Quest popup                                    | “Selesaikan Quest Untuk Mendapatkan” panel title                                           | `quest` anchor; source match 0.9999                         | Completed quest rewards are not restaurant upgrade state                                |

`main_lobby_event_nav`, `restaurant_hub`, `leaderboard`, and `quest` have
exact-screen title/navigation anchors. The `event.png`, `current.png`,
`restaurant.png`, and `shop.png` frames show event reward/landing content; in
particular, `restaurant.png` and `current.png` are not the Restaurant hub. The
UI displays a shortcut to the general Event Shop, but none of those frames
supplies a reliable shop-specific `ui:` anchor, so the automated classifier
returns `unknown`. The Restaurant Upgrade Shop is not shown at all.

## Evidence ledger (not ShopState)

The local observations are retained as context only:

- Leaderboard: Partner **5/5**, player score **6,713**.
- General Event Reward Shop: event balance **725**; visible reward prices
  **650**, **500**, and **70**.
- Restaurant hub: the **Mulai** control displays a ticket icon and **1**.

These values do not populate `ShopState`: partner count is not customer
capacity, leaderboard score is not upgrade level, event currency is not Food
Coins, reward prices are not station upgrade costs, and the start ticket is not
an observed upgrade. No ticket was spent.

## Fixture policy

Only privacy-minimized crops are committed under
`assets/fixtures/ui_calibration/`; full account screenshots remain in ignored
`logs/mlbb-calibration/`. Crops are evidence anchors for regression tests, not
general-purpose recognizers. Restaurant hub, leaderboard and quest templates are
source-derived; they do not prove generalization to changed UI states. A screen
without a matching `ui:` anchor must remain `unknown`; screen identity must
never be inferred from color or layout alone.
