# Cosori SmartSync

A lightweight, modular Python bridge that connects a **Cosori Smart Nutrition Scale** (`CNS-R002S-S` / VeSync VSV3 BLE protocol) directly to a self-hosted **SparkyFitness** instance — keeping the scale's full two-way experience (live kcal, carbs, protein, fat, and salt on the screen + physical **tick** button confirmation to log entries) without needing the VeSync cloud app.

## Architecture

| File | Responsibility |
| --- | --- |
| `cosori_smartsync/scale_client.py` | Pure `bleak` + `cryptography` async VSV3 BLE client (framing, checksum, 16-bit DH + AES-128-CBC handshake, live weight stream, nutrition display push, tick callback). Accepts a MAC string or Bleak `BLEDevice`. |
| `cosori_smartsync/sparky_client.py` | Pure `httpx` async REST client for SparkyFitness (`x-api-key` auth, barcode lookup, search/recent/top foods, auto-caching external foods via `POST /api/foods`, unit-matched `POST /api/food-entries` with optional `notes`). |
| `cosori_smartsync/mqtt_bridge.py` | Optional async MQTT bridge (`aiomqtt`) with **Home Assistant MQTT Auto-Discovery** and remote `scan`/`clear` command topics. Disabled when `MQTT_HOST` is unset. |
| `cosori_smartsync/scanner.py` | Optional Linux `evdev` HID barcode scanner listener for headless USB / 2.4GHz / Bluetooth scanners in keyboard wedge mode. |
| `cosori_smartsync/service.py` | Thin FastAPI orchestrator tying BLE, SparkyFitness, MQTT, `evdev`/`stdin` barcode inputs, and guardrails (`DRY_RUN`, min weight, stale reading check, tick debounce) together. |
| `cosori_smartsync/run.py` | Unified container entrypoint: loads `/data/options.json` + Supervisor MQTT credentials in Home Assistant OS, or `.env`/env vars in standalone Docker. |
| `cosori_smartsync/ui.html` | Single-file, zero-CDN mobile-first kitchen web UI served at `GET /` (uses relative URLs for Home Assistant Ingress compatibility). |
| `cosori_smartsync/config.yaml` / `Dockerfile` | Home Assistant App (Add-on) manifest and multi-arch container image (shared with `docker-compose.yml`). |
| `service.py` | Thin root launcher shim forwarding to `cosori_smartsync/service.py` for local development. |
| `test_hardware.py` | Standalone CLI to verify connecting, pushing macros, and catching the tick button on real hardware. |
| `docker-compose.yml` | Standalone Linux / Raspberry Pi / LXC Docker Compose deployment. |
| `systemd/cosori-smartsync.service` | Bare-metal Linux / LXC `systemd` service template. |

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

## Headless Deployment

### Option A: Home Assistant App (Add-on) — Recommended for HAOS

1. In Home Assistant, go to **Settings → Apps (Add-ons) → Add-on Store → ⋮ → Repositories**.
2. Add:
   ```text
   https://github.com/C0NN0RAD0/cosori-smartsync
   ```
3. Install **Cosori SmartSync**, set `sparky_url` and `sparky_token` in **Configuration** (keep `dry_run: true` for your first test), and start the app.
4. Click **Cosori Scale** in the sidebar (Ingress). If Mosquitto is installed, MQTT auto-discovery configures itself automatically via Home Assistant Supervisor.

> On Linux / Home Assistant OS, `cosori_mac` can usually be left blank because BlueZ provides the real Bluetooth MAC address automatically.

### Option B: Standalone Docker Compose (Linux / Raspberry Pi / Proxmox LXC)

```bash
cp .env.example .env
# Edit SPARKY_URL, SPARKY_TOKEN, and optionally MQTT_HOST / SCANNER_DEVICE
docker compose up -d --build
```

The container uses `network_mode: host` and mounts `/var/run/dbus:/var/run/dbus:ro` for BlueZ BLE access.

### Option C: Bare-Metal Linux (`systemd`)

```bash
sudo cp systemd/cosori-smartsync.service /etc/systemd/system/
# Edit paths / User / SupplementaryGroups if not installing in /opt/cosori-smartsync
sudo systemctl daemon-reload
sudo systemctl enable --now cosori-smartsync
```

### USB / 2.4GHz HID Barcode Scanner (`evdev`)

On headless Linux (Docker, HAOS, Raspberry Pi, LXC), Cosori SmartSync can read barcodes directly from a USB or 2.4GHz/Bluetooth HID scanner without a focused terminal:

- **Home Assistant App:** Set `scanner_device: auto` (or `/dev/input/by-id/...`) and `scanner_grab: true`.
- **Docker Compose:** Uncomment the `/dev/input:/dev/input:ro` volume and `group_add: [input]` lines in `docker-compose.yml`, and set `SCANNER_DEVICE=auto` in `.env`.
- **Bare-metal Linux:** Set `SCANNER_DEVICE=auto` in `.env` and ensure the service user belongs to the `input` group.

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
- `text` — **Scan Barcode** (submit a barcode straight from HA dashboards or `text.set_value`)
- `button` — **Clear Food** (one-tap clear on the device page / dashboard)

### MQTT Command Topics
- `cosori_smartsync/command/scan` — plain barcode text (`7394376616037`, surrounding quotes stripped automatically) or JSON (`{"barcode": "...", "meal_type": "Lunch", "notes": "..."}`)
- `cosori_smartsync/command/select` — SparkyFitness `food_id` or JSON (`{"food_id": "...", "meal_type": "Dinner", "notes": "..."}`)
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
| `SCANNER_DEVICE` | *(disabled)* | Linux `evdev` HID scanner (`auto` or `/dev/input/...`) |
| `SCANNER_GRAB` | `true` | Exclusively grab the `evdev` scanner device |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | HTTP bind address and port |
| `WEB_PASSWORD` | *(disabled)* | Optional password for WebUI & HTTP API (login cookie + Bearer / `X-API-Key` / Basic Auth) |
| `AUTH_BYPASS_HOSTS` | *(unset)* | Comma-separated IPs, CIDRs (e.g. `192.168.1.0/24`), or hostnames exempt from `WEB_PASSWORD` |
| `AUTH_BYPASS_HOSTS_ONLY` | `false` | When `true`, returns `403 Forbidden` (no UI rendered) to any client outside `AUTH_BYPASS_HOSTS` / HA Ingress |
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
