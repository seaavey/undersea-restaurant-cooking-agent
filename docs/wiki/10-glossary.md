# Glossary

The game UI is Indonesian; code and docs are English. This table is the
authoritative mapping.

## UI text

| Indonesian                             | English                                     | Where seen                       |
| -------------------------------------- | ------------------------------------------- | -------------------------------- |
| Mulai                                  | Start                                       | yellow lobby button              |
| Tingkatkan                             | Upgrade                                     | cyan button left of Mulai        |
| Tergesa 10%                            | Urgent 10 %                                 | red header on an order card      |
| Bahan tidak tersedia: Bawang Bombai    | Ingredient unavailable: onion               | over the counter                 |
| Restoran ini akan segera ditutup       | This restaurant is closing soon             | bubble at session end            |
| Apa kamu siap?                         | Are you ready?                              | starfish greeting, session start |
| Kumpulkan                              | Collect                                     | generic button                   |
| Piza                                   | Pizza                                       | menu label spelling              |
| Es Krim                                | Ice cream                                   | menu label                       |
| Kentang Goreng                         | French fries                                | menu label                       |
| Ayam Goreng                            | Fried chicken                               | menu label                       |
| Bawang Bombai                          | Onion                                       | ingredient                       |
| Quest                                  | Quest                                       | event menu                       |
| Manajer                                | Manager                                     | event menu                       |
| Persiapan / Hero / Koleksi / Inventori | Preparation / Hero / Collection / Inventory | main lobby tabs                  |
| Menit / Detik                          | minutes / seconds                           | event countdown                  |

## Code terms

| Term              | Meaning                                                                   |
| ----------------- | ------------------------------------------------------------------------- |
| `OrderSlot`       | one waiting customer plus their order card data                           |
| `deadline_fill`   | 0..1 fraction read from a card's vertical meter (smaller = more urgent)   |
| `timer_ratio`     | 0..1 bar reading from the top-centre session bar (**meaning unverified**) |
| `canonical_item`  | normalised dish key (`pizza`, not `Piza`)                                 |
| `TemporalTracker` | requires N-of-M frames agreement before a detection counts                |
| `ProgressDrain`   | per-station progress history → `slope`, `almost_ready`                    |
| `LayoutProfile`   | ROIs + anchors + base resolution, scalable to any screen                  |
| `anchor`          | a named point or box in a profile (`deadline`, `progress:<station>`)      |
| `roi`             | named region of interest (`orders`, `customers`, `timer`)                 |
| `validated`       | recipe flag; only `true` recipes may be cooked                            |
| `dry_run`         | config flag; when true, no tap is sent to the device                      |
| `passive`         | session mode that never force-closes the game                             |
| `bounded`         | session mode with a hard wall-clock budget                                |
| `watchdog`        | thread that enforces the budget even if the body hangs                    |
| `forbidden`       | profile zones that may never be tapped (purchase/top-up)                  |
| `entry gate`      | detection + tap of the lobby Mulai button                                 |
| `sidecar`         | the `.json` next to a template PNG that names it                          |
| `screencap`       | `adb exec-out screencap -p`, the frame source                             |
| `Jev`             | optional decision model adapter (`jev_client.py`)                         |
| `OpenJev`         | alternate Jev provider (Codiv)                                            |

## Mode names

| Name             | Meaning                        |
| ---------------- | ------------------------------ |
| `jev-1.13-free`  | OpenCode inference model id    |
| `openjev-latest` | Codiv model id                 |
| `clef-flash-1.0` | Codiv visual-analysis model id |
