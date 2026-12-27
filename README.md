# Cosori SmartSync

A lightweight, modular Python bridge that connects a **Cosori Smart Nutrition Scale** (`CNS-R002S-S` / VeSync VSV3 BLE protocol) directly to a self-hosted **SparkyFitness** instance — keeping the scale's full two-way experience (live kcal, carbs, protein, fat, and salt on the screen + physical **tick** button confirmation to log entries) without needing the VeSync cloud app.

## Architecture

| File | Responsibility |
| --- | --- |
| `scale_client.py` | Pure `bleak` + `cryptography` async VSV3 BLE client (framing, checksum, 16-bit DH + AES-128-CBC handshake, live weight stream, nutrition display push, tick callback). Accepts a MAC string or Bleak `BLEDevice`. |
| `sparky_client.py` | Pure `httpx` async REST client for SparkyFitness (`x-api-key` auth, barcode lookup, search/recent/top foods, auto-caching external foods via `POST /api/foods`, unit-matched `POST /api/food-entries` with optional `notes`). |
| `mqtt_bridge.py` | Optional async MQTT bridge (`aiomqtt`) with **Home Assistant MQTT Auto-Discovery** and remote `scan`/`clear` command topics. Disabled when `MQTT_HOST` is unset. |
| `service.py` | Thin FastAPI orchestrator tying BLE, SparkyFitness, MQTT, a `stdin` barcode listener, and guardrails (`DRY_RUN`, min weight, stale reading check, tick debounce) together. |
| `ui.html` | Single-file, zero-CDN mobile-first kitchen web UI served at `GET /`. |
| `test_hardware.py` | Standalone CLI to verify connecting, pushing macros, and catching the tick button on real hardware. |

## Quick Start

### 1. Install dependencies
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Configure `.env`
```bash
cp .env.example .env
```
Edit `.env` with:
- `SPARKY_URL` — Your SparkyFitness base URL (e.g. `https://sparky.example.com`)
- `SPARKY_TOKEN` — API key generated in SparkyFitness (`POST /api/identity/user/generate-api-key` or Settings → API Keys)
- `COSORI_MAC` — Your scale's real 6-byte Bluetooth MAC address (**required on macOS**, where CoreBluetooth hides real MACs behind UUIDs; optional on Linux)
- `DRY_RUN=true` for your first test, then switch to `DRY_RUN=false`

> **How to find your scale's MAC address:** On Linux/Android run `bluetoothctl scan on` or check **nRF Connect**. On macOS you can inspect it with PacketLogger or nRF Connect on your phone.

### 3. Verify hardware (optional)
```bash
.venv/bin/python test_hardware.py
```
Turn on the scale, confirm `"Test Food"` updates live on the screen when you place a weight on it, and press the physical **tick** button.

### 4. Run the bridge service
```bash
.venv/bin/python service.py
```
- **Web UI (Mac):** `http://localhost:8000`
- **Web UI (iPhone on same Wi-Fi):** `http://<your-ip>:8000` (*Share → Add to Home Screen* for app mode)
- **Terminal / USB HID scanner:** Just scan or type a barcode and press Enter directly in the running terminal.

## HTTP API

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Mobile-first kitchen web UI |
| `GET` | `/status` | Live scale state, active food, scaled macros, `dry_run`, MQTT status, and `last_event` |
| `POST` | `/scan` | `{"barcode": "7394376616037", "meal_type": "Lunch", "notes": "..."}` (`meal_type` and `notes` optional) |
| `GET` | `/foods/quick?limit=10` | Recent and top foods from SparkyFitness |
| `GET` | `/foods/search?q=chicken&limit=15` | Search SparkyFitness foods by name (for loose/non-barcode items) |
| `POST` | `/select` | `{"food_id": "<uuid>", "meal_type": "Dinner", "notes": "..."}` — push a non-barcode food to the scale |
| `POST` | `/clear` | Clear active food and exit nutrition-display mode on the scale |

## iOS Shortcut Recipe

1. **Scan QR/Barcode**
2. **Get Contents of URL**
   - URL: `http://<bridge-ip>:8000/scan`
   - Method: `POST`
   - Headers: `Content-Type: application/json`
   - Body (JSON): `{"barcode": <Scanned Value>}`
3. **Show Notification** with `food.name` from the response (or `Get Dictionary Value` → `food` → `name`).

## Home Assistant (MQTT Auto-Discovery)

Set `MQTT_HOST` in `.env` (and credentials if your broker requires them):
```env
MQTT_HOST=192.168.1.10
MQTT_PORT=1883
MQTT_USERNAME=mqtt_user
MQTT_PASSWORD=mqtt_pass
MQTT_PREFIX=cosori_smartsync
MQTT_DISCOVERY_PREFIX=homeassistant
```

Home Assistant automatically discovers a **Cosori Smart Nutrition Scale** device with:
- `binary_sensor` — **Connected** (`ON`/`OFF`)
- `sensor` — **Weight** (`g`, attributes: `unit`, `stable`)
- `sensor` — **Battery** (`%`)
- `sensor` — **Active Food** (food name, attributes: `meal_type`, `brand`, `source`, `per_100g`)
- `sensor` — **Last Logged** (e.g. `28.0g Oat Drink`, attributes: `status`, `food`, `weight_g`, `meal_type`, `timestamp`)

### MQTT Command Topics
- `cosori_smartsync/command/scan` — plain barcode text (`7394376616037`) or JSON (`{"barcode": "...", "meal_type": "Lunch", "notes": "..."}`)
- `cosori_smartsync/command/clear` — clears active food on the scale

### Example HA Announcement Automation
```yaml
alias: Announce logged scale food
trigger:
  - platform: state
    entity_id: sensor.cosori_smart_nutrition_scale_last_logged
condition:
  - condition: template
    value_template: "{{ state_attr('sensor.cosori_smart_nutrition_scale_last_logged', 'status') == 'logged' }}"
action:
  - service: tts.speak
    data:
      message: "Logged {{ states('sensor.cosori_smart_nutrition_scale_last_logged') }}"
```

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `SPARKY_URL` | *(required)* | SparkyFitness base URL (with or without `/api`) |
| `SPARKY_TOKEN` | *(required)* | SparkyFitness API key (`x-api-key`) |
| `SPARKY_VERIFY_SSL` | `true` | Set `false` for self-signed LAN certs |
| `SPARKY_BARCODE_PROVIDER_ID` | *(unset)* | Optional UUID of a specific barcode provider |
| `COSORI_ADDRESS` | *(auto-scan)* | Optional BLE address / macOS UUID to pin |
| `COSORI_MAC` | *(unset)* | Real 6-byte MAC address (**required on macOS**) |
| `DRY_RUN` | `true` | When `true`, logs what would be posted without writing to SparkyFitness |
| `DEFAULT_MEAL_TYPE` | `auto` | `auto` (time-of-day) or fixed name (`Breakfast`, `Lunch`, `Dinner`, `Snacks`) |
| `ENTRY_NOTE` | `Logged via Cosori Smart Scale` | Default note attached to entries (set empty to omit) |
| `MIN_WEIGHT_G` | `1.0` | Reject tick confirmations below this weight |
| `STALE_READING_SECONDS` | `10.0` | Reject tick confirmations older than this |
| `TICK_DEBOUNCE_SECONDS` | `2.0` | Ignore rapid repeat ticks inside this window |
| `RECONNECT_DELAY_SECONDS` | `3.0` | Retry delay after BLE errors |
| `ENABLE_STDIN` | `true` | Listen for barcodes on terminal `stdin` |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | HTTP bind address and port |
| `MQTT_HOST` | *(disabled)* | MQTT broker hostname to enable HA auto-discovery |
| `MQTT_PORT` | `1883` | MQTT broker port |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | *(unset)* | Optional MQTT credentials |
| `MQTT_PREFIX` | `cosori_smartsync` | Base MQTT topic prefix |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | HA MQTT discovery prefix |
| `MQTT_WEIGHT_THROTTLE_SECONDS` | `0.5` | Throttle interval for unsettled live weight updates |

## Protocol Notes (VeSync VSV3)
- Custom GATT service `0xFFF0` (`0xFFF1` Notify, `0xFFF2` Write) with `0xA5` outer framing and additive complement checksum (`sum(frame) & 0xFF == 0xFF`).
- Handshake: `0x4201` (16-bit Diffie-Hellman key exchange → `K1 = SHA256(str(shared) + "," + reversed_mac)[:16]`), followed by `0x4202` (AES-128-CBC/PKCS7 session IV bind).
- Telemetry & control: `0xA187` (live weight/unit/stable), `0x444C` (foreground display mode), `0x4444` (20-char name + 11 × `uint24 LE` nutrients in tenths, sodium in mg), `0x444A` (physical `SET`/tick, `LEFT`, `RIGHT` buttons).
