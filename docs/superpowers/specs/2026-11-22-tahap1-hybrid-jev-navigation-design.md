# Tahap 1 Design — Hybrid Codiv JEV + Full Navigation + Real HUD Ticket Balance + Safe Multi-Round Orchestrator

Date: 2026-11-22  
Branch: `impl/undersea-agent-core`

## Intent & Scope

Implement **Tahap 1** of the **Opsi 1 (Hybrid)** architecture with zero live
taps and zero tickets spent:

- Local OpenCV + deterministic scheduler handles fast state detection, safety
  enforcement, and calibrated execution.
- **Codiv-only JEV** (`codiv` = `openjev-latest` for ambiguous decision
  arbitration, `codiv-visual` = `clef-flash-1.0` for read-only visual
  diagnostics on `UNKNOWN` screens) is enabled, health-checked, and logged for
  collaborative debugging.
- **Tahap 2 (out of scope here):** manual `scrcpy` 30 fps recording with _Show
  taps_, station/gesture calibration, validated recipes, and live cooking.

## User Decisions Recorded

1. Friend-invite modals (`"Dari Saudara"`, e.g. Card Brawl invites blocking
   `Mulai`) are automatically declined via **`Tolak`**.
2. JEV provider is **Codiv only** (`codiv` + `codiv-visual`).

## Component Design

1. **Real HUD Ticket Balance Reader (`core/ticket_guard.py`,
   `tools/harvest_hud_digits.py`, `assets/templates/hud_digits/`)**
   - Harvest 0–9 HUD font templates strictly from non-ticket top-bar counters
     (coins, cash, temp storage) so real ticket frames (`49`, `45`, `44`, `43`)
     remain 100% held-out.
   - Read the top-right ticket balance gated by `hud:ticket_icon` correlation
     (`>= 0.85`), un-dimmed icon brightness (`>= 75.0`, rejecting darkened modal
     overlays), and per-digit correlation (`>= 0.70`), separate from the
     per-round `1` cost badge on `Mulai`.
   - Mark the three top-HUD `+` top-up buttons in
     `assets/profiles/itel_p661n_1612x720.yaml` `forbidden`.

2. **Navigation Fixes (`core/game_navigator.py`, `assets/templates/nav/`)**
   - `EVENT_MENU`: tap blue `▶` arrow via `tap_box` on `nav:event_resto`, with
     left-sidebar `nav:event_resto_tab` fallback (used only inside `EVENT_MENU`,
     never for screen classification) and fail-closed exit after 2 unsuccessful
     attempts.
   - `INVITE_POPUP`: detect `nav:invite_decline` (`Tolak`) above `button:mulai`
     and tap `Tolak`.
   - `ROUND_END`: detect `nav:round_confirm` (`Konfirmasi` on `"Tagihan"`) above
     `nav:gameplay_clock` and tap `Konfirmasi`.
   - Load `forbidden` regions from `LayoutProfile` in `build_navigator()`,
     enforce `ticket_reader` gate before `TAP_MULAI`, and attach read-only
     `visual_advisor` (`JevClient.diagnose_screen`) output to `NavResult` on
     `UNKNOWN`.

3. **Codiv Visual Diagnostics & Healthcheck (`core/jev_client.py`,
   `config.yaml`, `main.py jev-check`)**
   - Add `JevClient.diagnose_screen()` (JPEG data URL payload to `codiv-visual`,
     clamped to enumerated `ALLOWED_SCREEN_CLASSES` and
     `ALLOWED_DIAGNOSTIC_ACTIONS`, never emitting coordinates) and
     `JevClient.healthcheck()` (never exposes API keys).

4. **Safe Multi-Round Orchestrator (`core/session_orchestrator.py`,
   `main.py play`)**
   - Loop
     `navigate -> read HUD balance -> (gate) -> TAP_MULAI -> round -> confirm Tagihan`
     up to `--max-rounds` or `--until-empty`.
   - Fail-closed gates: never spend tickets in `--dry-run`, when ticket balance
     is unknown or `0`, or when `validated_recipes == 0`.
