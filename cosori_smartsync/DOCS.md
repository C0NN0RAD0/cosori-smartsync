# Cosori SmartSync — Home Assistant App

Two-way BLE bridge between your **Cosori Smart Nutrition Scale** (`CNS-R002S-S` / VeSync VSV3) and a self-hosted **SparkyFitness** instance.

## Setup

1. Open **Configuration** and fill in:
   - `sparky_url`: Base URL of your SparkyFitness instance (e.g. `https://sparky.example.com`)
   - `sparky_token`: Your SparkyFitness API key (`x-api-key`)
   - `sparky_verify_ssl`: Set to `false` if using a self-signed LAN certificate
   - `dry_run`: Keep `true` for your first test, then switch to `false` to log entries
2. Start the app.
3. Turn on your Cosori scale — it will connect automatically via Home Assistant's Bluetooth adapter (`host_dbus`).
4. Open **Cosori Scale** from the Home Assistant sidebar (Ingress) to search foods, pick recent/top/scale-preset items (`GET /presets`, `POST /presets/{slot_id}`), sync your top foods onto the scale's buttons (`POST /presets/sync`, `POST /presets/add`, `DELETE /presets/{slot_id}`), scan barcodes with the built-in local camera/photo scanner (zero external CDN), or review/sync offline weighings from the **History** tab.

## Offline Weighing History (`0x4446`)

Preset weighings confirmed while the scale is disconnected are automatically queried on connect and tracked in `/data/cosori_state.json`.

- **Safe first run:** Existing historical records stay visible in the **History** tab for manual Log (`✓`) / Dismiss (`×`) instead of spamming SparkyFitness.
- **`auto_sync_offline_history`** *(optional, default `true`)*: Automatically logs new offline weighings recorded after that initial checkpoint using their original local timestamp. Set to `false` to always review them manually in the **History** tab.

## Bluetooth / Scale Discovery (No MAC Needed)

Leave **`cosori_address`** and **`cosori_mac`** blank on Home Assistant:

- **Auto-discovery:** When `cosori_address` is blank, the app automatically connects to the first Cosori Nutrition Scale that wakes up. You only need to set `cosori_address` if you own multiple Cosori scales and want to pin a specific one.
- **No MAC override needed on Linux / HAOS:** `cosori_mac` is only needed on macOS (where CoreBluetooth hides real MAC addresses behind random UUIDs). On Home Assistant, BlueZ provides the real 6-byte Bluetooth MAC address automatically with zero traffic sniffing.

If you ever want to see your scale's MAC address (for pinning one of multiple scales or testing on macOS):

1. Turn on the scale with this app running and check the **Log** tab for:
   `VSV3 handshake complete for XX:XX:XX:XX:XX:XX`
2. Or check **Settings → Devices & Services → Bluetooth → Advertisement Monitor** in Home Assistant (or **nRF Connect** on Android).

## MQTT Auto-Discovery

If the official **Mosquitto broker** add-on is installed and `mqtt_enabled` is `true` with `mqtt_host` left blank, Cosori SmartSync automatically pulls MQTT credentials from Home Assistant Supervisor and publishes:

- `binary_sensor` — Connected
- `sensor` — Weight (`g`, attributes: `unit`, `stable`)
- `sensor` — Battery (`%`)
- `sensor` — Active Food
- `sensor` — Last Logged
- `text` — Scan Barcode (type or call `text.set_value` to push a barcode to the scale)
- `button` — Clear Food (clears the active food on the scale)

MQTT command topics (surrounding quotes are stripped automatically):
- `cosori_smartsync/command/scan` — plain barcode (`7394376616037`) or JSON (`{"barcode": "...", "meal_type": "Lunch", "notes": "..."}`)
- `cosori_smartsync/command/select` — SparkyFitness `food_id` or JSON (`{"food_id": "...", "meal_type": "Dinner", "notes": "..."}`)
- `cosori_smartsync/command/clear` — clears active food on the scale

To use a different broker, fill in `mqtt_host`, `mqtt_port`, `mqtt_username`, and `mqtt_password`.

## USB / 2.4GHz HID Barcode Scanner

Plug a USB or 2.4GHz wireless barcode scanner into your Home Assistant host and set:

- `scanner_device`: `auto` (or an explicit `/dev/input/by-id/...` path)
- `scanner_grab`: `true` (prevents scanned digits leaking to the host console)

Restart the app after plugging in or changing the setting.

## Security & Password Protection

- **Home Assistant Sidebar (Ingress)** is already protected by your Home Assistant login.
- **Direct port `8000` (LAN / iOS Shortcuts):** Set the optional `web_password` option to lock down both the WebUI and API:
  - Browsers see a dark-mode login screen with a 30-day signed `HttpOnly` cookie (works cleanly with iOS Safari *Add to Home Screen*).
  - Home Assistant Ingress requests (`172.30.32.2` with `X-Ingress-Path`) bypass the password automatically so you aren't prompted twice.
  - Set `auth_bypass_hosts` to a comma-separated list of IPs, CIDRs (e.g. `192.168.1.0/24`), or hostnames to skip authentication for trusted devices.
  - Set `auth_bypass_hosts_only: true` to **block everyone else with `403 Forbidden`** (nothing renders, no password needed). Leaving `auth_bypass_hosts` blank with `auth_bypass_hosts_only: true` restricts access strictly to Home Assistant Ingress.
  - iOS Shortcuts / `curl` can authenticate with `Authorization: Bearer <password>`, `X-API-Key: <password>`, or HTTP Basic Auth.

## iOS Shortcuts / External API

Port `8000` is optionally exposed for direct LAN requests (such as iOS Shortcuts):

```http
POST http://<home-assistant-ip>:8000/scan
Content-Type: application/json

{"barcode": "7394376616037"}
```
