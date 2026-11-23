# PROGRESS.md — GameNavigator (end-to-end MLBB → Restoran Bawah Laut)

Catatan ini merekam milestone navigasi 22 November. Putaran terbatas berikutnya
menghasilkan 40 dan 45 item menurut panel hasil game. Lihat
[laporan perangkat v2](docs/performance/gameplay-reliability-v2.md) dan
[laporan v3 offline](docs/performance/gameplay-reliability-v3.md).

Status ditulis: 22 Nov 2026, ~18:30 WIB. Branch: `impl/undersea-agent-core`.
**Tidak ada commit, push, atau merge.** Device: itel P661N `10608373C6104128`.
Saat file ini ditulis HP **sudah dilepas dari ADB** (user ambil untuk main),
jadi semua angka di bawah adalah hasil pengukuran yang sudah terjadi, bukan
pembacaan ulang.

---

## Ringkasan satu baris

AI bisa membuka MLBB dari app tertutup dan mencapai halaman Restoran Bawah Laut
+lolos masuk ke gameplay **tanpa tap manual**. Belum ada satu pun aksi gameplay
(cooking/serving) yang dijalankan atau diklaim berhasil.

---

## Yang sudah PASS (bukti nyata dari HP)

| #   | Tahap                                    | Bukti                                                                                                               |
| --- | ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| 1   | Preflight ADB/orientasi/package          | `mCurrentFocus=com.mobile.legends/com.moba.unityplugin.MobaGameUnityActivity`, frame 1612x720 landscape             |
| 2   | Home/lobby → Event → Restoran Bawah Laut | tap (109,344) conf 1.000, diff 46.74, `entry_ready`                                                                 |
| 3   | APP_CLOSED → launch → lobby              | dari Settings, `LAUNCH_APP` → `LOBBY`, evidence `001_lobby_launch.png`                                              |
| 4   | Full chain 1 perintah                    | `APP_CLOSED → LOBBY → UNDERSEA_RESTAURANT` (2 tap, 2 transisi terverifikasi)                                        |
| 5   | Mulai → GAMEPLAY_CONFIRMED               | tap (1395,648)/(1396,647) conf 0.861-0.952 → clock badge → `reached`, `gameplay_proven: true`, `ticket_spent: true` |
| 6   | Fail-closed layar tak dikenal            | status `unknown_screen`, **0 tap**, langsung stop                                                                   |
| 7   | Navigasi tidak pakai tiket               | tiket 1 sebelum/sesudah semua run navigasi-saja                                                                     |
| 8   | Deteksi order live di dalam gameplay     | 3 customer: chicken / pizza / chicken, conf 0.971/0.857/0.971, tap point (717,187)(960,188)(1205,186)               |
| 9   | Fryer occupancy live                     | `occupied`, L delta 197.4 / R 143.43 → hanya occupancy, bukan `ready`                                               |

Suite: **253 passed, 1 skipped** (skip = fixture frame di `logs/` yang
gitignored, bukan regresi).

---

## Yang BELUM terbukti / jangan diklaim

- **Tidak ada cooking atau serving otomatis.** Nol aksi gameplay dijalankan.
  Round yang sempat jalan menghasilkan skor 0 (`Pesanan Diterima: 0`,
  `Item yang Disajikan: 0`) karena memang tidak ada tap gameplay.
- **`ready` fryer masih mustahil** — hanya `idle`/`occupied` yang bisa dibaca
  dari piksel (lihat `docs/state_evidence_fryer.md`).
- **`ENTRY_SCREEN` tidak pernah teramati** sebagai state terpisah. Build event
  2026 ini melompat langsung dari halaman Restoran ke gameplay.
- **`EVENT_MENU` == `UNDERSEA_RESTAURANT`** di build ini. Tombol Event di lobby
  langsung membuka halaman Restoran, tidak ada hub perantara.

---

## Temuan penting (jangan "diperbaiki" balik)

1. **Popup butuh 2 aturan, bukan 1.** Ada dua build popup dengan X berbeda:
   - Avatar overlay: X melingkar, `nav:popup_close` 1.000, `nav:event` turun
     ~0.36.
   - "PROMO WAKTU TERBATAS": X putih biasa, dan `nav:event` **tetap 0.999
     menembus dim overlay** karena CCOEFF brightness-invariant. Satu-satunya
     pemisah adalah brightness patch: **95.2 bersih vs 16.2 dimmed** →
     `dimmed_patch_below: 55.0`.
2. **Clock badge punya 2 varian warna.** Badge bisa putih atau **pink**
   tergantung art sesi. Template putih cuma skor **0.786** di sesi pink (di
   bawah gate 0.85) → run live gagal `unknown_screen` padahal sudah di gameplay.
   Solusi: `nav:gameplay_clock_pink`; "salah satu ≥0.85 = gameplay". Terukur:
   pink 1.000 vs ≤0.816 di art lain; putih 0.949 vs ≤0.815.
3. **Urutan di `observe()` penting:** popup-X → clock → dim heuristic → mulai →
   event. Kalau dim heuristic ditaruh sebelum clock, frame gameplay yang gelap
   salah dibaca sebagai popup.
4. **Frame setelah tap adalah frame transisi.** Jangan masukkan state awal ke
   wanted set:
   - `"UNKNOWN"` di wanted set → halaman yang sudah tercapai dilaporkan
     `unknown_screen`.
   - `UNDERSEA_RESTAURANT` di wanted set saat tap Mulai → tap dilaporkan
     "reached" padahal belum tentu tiketnya membeli sesi.

---

## Bug live yang sudah diperbaiki (masing-masing ada test-nya)

| Bug                                               | Dampak                                                | Fix                                |
| ------------------------------------------------- | ----------------------------------------------------- | ---------------------------------- |
| `logging.Logger` tidak callable                   | crash **setelah** tap terkirim, semua evidence hilang | `_as_log_fn()`                     |
| `"UNKNOWN"` masuk wanted set                      | halaman tercapai dilaporkan `unknown_screen`          | hapus dari set                     |
| `UNDERSEA_RESTAURANT` masuk wanted set saat Mulai | sukses palsu                                          | hapus dari set                     |
| `result.steps` selalu kosong                      | run sukses tanpa jejak audit                          | `_finish()`                        |
| Dry-run `continue` sampai budget habis            | lapor "budget exhausted", bukan rencana aksi          | `_dry_run_report()`                |
| Nama screenshot tabrakan antar run                | before/after run sebelumnya tertimpa                  | subdir per run                     |
| Budget habis lapor state awal                     | sukses terbaca `failed final=APP_CLOSED`              | lapor state terakhir               |
| `cv2.imwrite('nav:event.png')`                    | nama file dengan `:` tidak tersimpan                  | `nav_event.png` + label di sidecar |

---

## File yang berubah (belum di-commit)

Baru:

```
core/game_navigator.py            state machine + gate + evidence
assets/templates/nav/             6 template + sidecar
  nav_event.png/.json
  nav_gameplay_clock.png/.json
  nav_gameplay_clock_pink.png/.json
  nav_popup_close.png/.json
  nav_popup_close_promo.png/.json
tests/test_game_navigator.py      15 test perilaku + gate
tests/test_navigator_real_frames.py 6 test real-frame
```

Dimodifikasi:

```
main.py            subcommand `navigate` (+ --tap-mulai, --max-steps)
config.yaml        section `navigator` (threshold, timeout, allow_ticket_spend)
```

Tidak disentuh (perubahan lokal user dari sebelumnya, dibiarkan apa adanya):
`CONTEXT.md`, `assets/templates/button_mulai.json`, `AGENTS.md`, `SESSION.md`,
`docs/state_evidence_products.md`, `tools/harvest_products.py`,
`tests/test_product_harvest.py`.

---

## Keadaan terakhir di device (saat ADB masih tersambung)

Run terakhir 18:28:17 — tap Mulai di (1395,648) conf 0.952, lalu transisi
**tidak terkonfirmasi dalam 25 s** (`status=failed`,
`final_state=UNDERSEA_RESTAURANT`, `ticket_spent=false`).

Dua kemungkinan, **belum diverifikasi**:

1. Tiket sudah habis sehingga tap Mulai tidak membeli sesi (tapi tiket terakhir
   terbaca 1 sebelum run), atau
2. sesi sempat mulai dan langsung berakhir / game menampilkan sesuatu yang bukan
   salah satu state yang dikenal.

Yang harus dicek berikutnya: screenshot
`logs/capture/navigator/20261122-182815/002_undersea_restaurant_TAP_MULAI.png`
dan baca tiket saat device tersambung lagi.

---

## Langkah lanjut (urutan yang disarankan)

1. **Cek tiket dulu** begitu HP tersambung lagi; jangan tap Mulai sebelum yakin
   ada tiket.
2. Investigasi kegagalan 18:28:17 (lihat screenshot di atas) — apakah ini
   kehabisan tiket atau state tak dikenal.
3. Kalau navigasi stabil, baru pertimbangkan aksi gameplay. Itu butuh keputusan
   terpisah dari lo, karena setiap ronde membakar tiket.

---

## Cara menjalankan ulang

```bash
cd ~/Projects/mlbb-cooking-agent

# read-only: lihat layar apa yang AI baca, tidak tap
.venv/bin/python main.py navigate --dry-run

# navigasi saja (tidak menyentuh tiket)
.venv/bin/python main.py navigate --live --yes

# sampai masuk gameplay (MENGHABISKAN TIKET, perlu izin)
.venv/bin/python main.py navigate --live --yes --tap-mulai

# suite
.venv/bin/python -m pytest -q
```

Laporan audit tiap run: `logs/navigator_report.json` Screenshot before/after per
run: `logs/capture/navigator/<stamp>/`
