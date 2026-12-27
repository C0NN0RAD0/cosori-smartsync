# Changelog

## 0.3.2
- Hardened BLE handshake on weak/noisy links: 20-byte chunked `0x4201` (3 retries × `2.5s`) and `0x4202` (2 retries × `3.0s`), plus a `150 ms` CCCD settle delay after `start_notify()`.
- Tuned ACK-paced `0x4444` streaming timeout to `1.0s` and raised default `keepalive_interval` to `0.30s` to reduce RF congestion on weak links.
- Added live **BLE Signal Strength (RSSI)** diagnostics in handshake/connect logs (with a weak-signal warning at `<= -82 dBm`), `/status`, WebUI pill (amber tint when weak), and a new Home Assistant MQTT diagnostic sensor (`signal_strength`).
- Returned clean `204 No Content` for `/favicon.ico` and `/apple-touch-icon*.png` to stop 404 access-log noise.

## 0.3.1
- Replaced the required `profiles` list schema in `config.yaml` with optional `profiles_json: str?` to fix Home Assistant Supervisor's `Missing option 'profiles' in root` error when upgrading existing installations (keeps hidden under *Show unused optional configuration options* too).

## 0.3.0
- Added **Family / Multi-User Profiles** (`profiles.py`): configure multiple SparkyFitness users (separate API keys kept strictly server-side via `PROFILES_JSON` / `PROFILES_FILE` or HA `profiles`), switch via WebUI pills, Home Assistant MQTT `select` entity (**Active Profile**), or scanning a printable **Code 128B profile sticker** (`GET /profiles/cards`, `PROFILE:<id>`), with optional `PROFILE_AUTO_REVERT_MINUTES` idle revert.
- Added **Scale Hardware Controls** decoded from live captures:
  - Auto-sleep timeout (`CMD_SET_STANDBY` / `0xA104`, 30–1800s) via `POST /scale/standby`, `SCALE_STANDBY_SECONDS`, and `test_hardware.py --standby`.
  - Display unit switching (`0xA182`) and enabled unit bitmask (`0x4102`) via `POST /scale/unit`, `POST /scale/unit-config`, and `test_hardware.py --unit`.
  - Compact `⚙` scale settings drawer in the WebUI weight card.
- Added **GitHub Actions CI & Multi-Arch GHCR Container Publishing** (`.github/workflows/ci.yml` and `.github/workflows/build-ha-app.yml`) for `amd64`, `aarch64`, and `armv7` images.

## 0.2.12
- Decoded **offline weighing history (`0x4446`)** byte-for-byte from live hardware captures (`record_id`, `weight_g`, `name`, 11-nutrient totals, unix timestamp, unit code).
- Added automatic querying on connect (`query_offline_history()`), persistent deduplication checkpoint (`/data/cosori_state.json` on HA, `.cosori_state.json` locally), and safe first-run behavior (pre-existing history stays visible for manual review instead of spamming SparkyFitness).
- Added REST endpoints: `GET /history`, `POST /history/refresh`, `POST /history/sync`, `POST /history/{record_key}/log`, and `POST /history/{record_key}/dismiss`.
- Added a **History** tab to the WebUI with live unsynced count (`History (N)`), **Reload History**, **Sync All**, and per-entry Log (`✓`) / Dismiss (`×`) buttons.
- Added decoded record output to `test_hardware.py --probe-history`.

## 0.2.11
- Added a **100% local, zero-CDN barcode scanner** to the WebUI (vendored `html5-qrcode` v2.3.8, Apache-2.0, served from `static/html5-qrcode.min.js`):
  - Live rear-camera scanning with native `BarcodeDetector` + ZXing fallback, 1D barcode scan box, torch toggle, audio beep/haptic feedback, and automatic cleanup on close/Escape/tab hide.
  - **Photo Scan** fallback (`<input type="file" capture="environment">`) so phone camera scanning still works over plain HTTP LAN IPs or for curved/small barcodes.
  - Global keyboard-wedge HID scanner capture when no text input is focused.
- Added **zero-MAC BLE auto-discovery** on macOS and Linux by extracting the scale's real 6-byte MAC from VeSync BLE manufacturer data (`0x06D0`).
- Added `--probe-history` (`CMD_QUERY_OFFLINE_HISTORY` / `0x4446`) to `test_hardware.py` and `query_offline_history_raw()` to `CosoriScaleClient`.
- Added an inline SVG favicon to `ui.html` to stop `/favicon.ico` 404 logs.

## 0.2.10
- Switched `0x4444` live nutrition streaming to ACK-paced requests (`flags=0x03`, `response_optional=True`, `timeout=0.8s`, 20-byte chunks) so at most one frame is in flight at a time — eliminating BlueZ HCI TX bufferbloat stalls and `0g → food → 0g` display flicker on weak BLE links (e.g. `-78 dBm` RSSI).
- Raised default `keepalive_interval` from `0.15s` to `0.25s` (still floored at `0.08s` on weight changes).
- Handled `0xA178` (`CMD_WAKE_EVENT`) at `DEBUG` level to keep normal logs quiet.

## 0.2.9
- Fixed `0x4443` preset loading by using 20-byte GATT chunking on all post-handshake commands (`0x4443`, `0x444C`, `0xA081`), logging query errors at `WARNING`, and caching presets in memory so they remain visible in the WebUI while the scale sleeps.
- Added `Cache-Control: no-store` on `GET /` so browsers and Home Assistant Ingress always load the latest `ui.html` after updates.
- Added full inline preset management to the **Scale** tab: live count (`Scale (N)`), **Reload from Scale** (`POST /presets/refresh`), **Edit** (`✎` / `PUT /presets/{slot_id}`), **Reorder** (`↑`/`↓` / `POST /presets/{slot_id}/move`), **Delete** (`×`), and **Sync Top Foods**.

## 0.2.8
- Added writing & syncing SparkyFitness foods directly onto the Cosori scale's built-in preset slots using the decoded `0x4440` command (verified byte-for-byte against live VeSync capture, 20-byte chunked).
- Added `POST /presets/sync`, `POST /presets/add`, and `DELETE /presets/{slot_id}`, plus **"Sync Top Foods to Scale"**, **pin (`+`)**, and **remove (`×`)** controls in the WebUI.
- Updated `.gitignore` to ignore `Cosori *.json` capture files.

## 0.2.7
- Added built-in Cosori scale preset support (`0x4443`): presets are loaded automatically on connect, selectable from the WebUI **Scale** tab (`GET /presets`, `POST /presets/{slot_id}`), and tracked via physical `<` / `>` button presses (`0x444A`).
- When logging a scale preset on Tick (`✓`), SmartSync first checks SparkyFitness for an exact-name match (case-insensitive) to avoid duplicate foods.
- Added diagnostic `INFO` logging for any unhandled inbound VSV3 frames to assist with reverse-engineering custom preset saves.

## 0.2.6
- Fixed `VSV3 K1 key is not established` race: `CosoriScaleClient.connected` now stays `False` until the VSV3 handshake completes, and `_activate_food` gracefully queues foods if a push fails mid-disconnect.
- Fixed quoted MQTT barcode payloads (e.g. `"7394376616037"` from Home Assistant's MQTT Publish UI) causing SparkyFitness HTTP 400 errors.
- Added native Home Assistant MQTT Auto-Discovery controls: **Scan Barcode** (`text` entity) and **Clear Food** (`button` entity), plus the `command/select` topic for loading non-barcode foods by `food_id`.

## 0.2.5
- Added `AUTH_BYPASS_HOSTS_ONLY` (`auth_bypass_hosts_only` in Home Assistant) to restrict access strictly to Home Assistant Ingress and configured `AUTH_BYPASS_HOSTS` IPs/CIDRs/hostnames — returning `403 Forbidden` with nothing rendered to anyone else, no password required.

## 0.2.4
- Fixed nutrition display flickering back to plain weight while sitting at 0g by matching VeSync's `0x4444` keepalive cadence (`0.15s` with `0.08s` floor) and 20-byte BlueZ-safe GATT chunking with a 5ms inter-chunk pacing delay.
- Increased `0x444C=0x01` activation ACK timeout to `1.0s` and cleared `_weight_changed_event` after the initial push to avoid racing/double-sending.
- Safely truncated multi-byte UTF-8 food names to `<= 20` bytes in `encode_food_context()`.
- Logged throttled `WARNING` messages when nutrition display pushes fail (and `mtu_size` at `DEBUG` on connect).

## 0.2.3
- Added optional WebUI & HTTP API password protection (`WEB_PASSWORD` / `web_password`) with a dark-mode login screen, 30-day signed `HttpOnly` cookie, and `Authorization: Bearer` / `X-API-Key` / Basic Auth support for iOS Shortcuts and `curl`.
- Added `AUTH_BYPASS_HOSTS` / `auth_bypass_hosts` for bypassing auth by IP, CIDR subnet, or hostname (resolved via DNS with a 60s cache).
- Home Assistant Ingress requests (`172.30.32.2` with `X-Ingress-Path`) automatically bypass the login screen.

## 0.2.2
- Fixed a BlueZ/Linux disconnect race where a transient/pre-connect `Connected=False` callback during `connect()` dropped the scale immediately in the UI and Home Assistant while leaving it connected in BlueZ.
- Suppressed noisy `GET /status` 200 OK polling lines from access logs (still visible when `log_level: DEBUG`).
- Simplified Home Assistant configuration UI: only essential options show upfront; optional/advanced fields are hidden under "Show unused optional configuration options" with friendly descriptions in `translations/en.yaml`.
- Added Bluetooth auto-discovery / "no MAC needed" guidance to `DOCS.md`.

## 0.2.1
- Fixed Home Assistant App Docker build by removing deprecated `build.yaml` and declaring `FROM python:3.13-slim` directly in `Dockerfile` (previously Supervisor fell back to Alpine `ghcr.io/home-assistant/base:latest`).

## 0.2.0
- Packaged as a Home Assistant App (Add-on) with Ingress sidebar UI, BlueZ `host_dbus`, USB/udev support, and Supervisor MQTT auto-discovery.
- Added standalone Docker Compose and Linux `systemd` deployment files.
- Added optional Linux `evdev` HID barcode scanner reader (`SCANNER_DEVICE=auto` or `/dev/input/...`).
- Updated `ui.html` to use relative API URLs for seamless Home Assistant Ingress support.

## 0.1.0
- Initial VSV3 BLE client, SparkyFitness REST integration, mobile kitchen UI, and Home Assistant MQTT Auto-Discovery bridge.
