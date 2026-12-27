# Cosori SmartSync

[![Home Assistant App](https://img.shields.io/badge/Home%20Assistant-App%20(Add--on)-41BDF5?logo=homeassistant&logoColor=white)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FC0NN0RAD0%2Fcosori-smartsync)
[![Python 3.13+](https://img.shields.io/badge/Python-3.13%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![SparkyFitness](https://img.shields.io/badge/SparkyFitness-REST%20API-22C55E)](#http-api)
[![BLE VSV3](https://img.shields.io/badge/BLE-VeSync%20VSV3-0EA5E9)](#protocol-notes-vesync-vsv3)

A lightweight, modular Python BLE-to-REST bridge that connects a **Cosori Smart Nutrition Scale** (`CNS-R002S-S` / VeSync VSV3 protocol) directly to a self-hosted **SparkyFitness** instance — keeping the scale's full native two-way experience (**live kcal, carbs, protein, fat, and salt on the scale display + physical tick button confirmation**) without the VeSync cloud app or modifying SparkyFitness.

## How It Works

```mermaid
flowchart LR
    Input["Barcode Scanner / Web UI / iOS Shortcut / HA MQTT"] --> Bridge["Cosori SmartSync Bridge"]
    Bridge -->|"Lookup & auto-cache"| Sparky["SparkyFitness API"]
    Sparky -->|"Per-100g macros"| Bridge
    Bridge -->|"Live BLE VSV3 push"| Scale["Cosori Scale Display"]
    Scale -->|"Physical TICK press (final g)"| Bridge
    Bridge -->|"POST /api/food-entries"| Sparky
    Bridge -->|"State & entities"| HA["Home Assistant (MQTT)"]
```

## Key Features

- **Full Two-Way Native Scale UX** — Streams live calories, carbs, protein, fat, and salt directly onto the Cosori screen (matching VeSync's cadence and 20-byte chunking for rock-solid display updates) and logs the final stabilized weight when you press the physical **tick (✓)** button.
- **SparkyFitness-First Lookup & Auto-Cache** — Queries your own SparkyFitness instance (`x-api-key`) so it uses your local DB first and falls back to your configured external providers (e.g. OpenFoodFacts), auto-saving new foods via `POST /api/foods` and matching serving units.
- **Non-Barcode Foods & Mobile Kitchen UI** — Zero-CDN dark-mode web UI served at `/` (and as a Home Assistant sidebar Ingress panel) with live weight readout, **Recent / Top / Scale** presets, instant search, meal-type override, and entry notes.
- **Multiple Input Methods** — Web UI, USB / 2.4GHz / Bluetooth HID barcode scanners (`evdev` on headless Linux or `stdin` in a terminal), iOS Shortcuts (`POST /scan`), and Home Assistant MQTT (`command/scan`, `command/select`, `command/clear`).
- **Home Assistant Native App + MQTT Auto-Discovery** — One-click repository install with BlueZ `host_dbus`, Ingress, automatic Supervisor Mosquitto discovery, and 7 auto-discovered entities (sensors + `Scan Barcode` text input + `Clear Food` button).
- **Flexible Security & Guardrails** — Optional password login (`WEB_PASSWORD`), IP/CIDR/hostname bypass (`AUTH_BYPASS_HOSTS`), allowlist-only mode (`AUTH_BYPASS_HOSTS_ONLY=true`), `DRY_RUN=true` default, minimum weight check, stale-reading rejection, and tick debouncing.

---

## Installation & Deployment

### Option 1: Home Assistant App (Add-on) — Recommended for HAOS

[![Open your Home Assistant instance and show the add app repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FC0NN0RAD0%2Fcosori-smartsync)

Or add manually:
1. Go to **Settings → Apps (Add-ons) → Add-on Store → ⋮ → Repositories**.
2. Add:
   ```text
   https://github.com/C0NN0RAD0/cosori-smartsync
   ```
3. Install **Cosori SmartSync**.
4. Open **Configuration** and fill in `sparky_url` and `sparky_token` (keep `dry_run: true` for your first test).
5. Start the app and open **Cosori Scale** from your Home Assistant sidebar (Ingress).

> **Good to know on Home Assistant OS:**
> - Leave `cosori_address` and `cosori_mac` **blank** — BlueZ auto-discovers the scale and reads its real MAC address automatically (no packet sniffing needed).
> - If the official **Mosquitto broker** add-on is installed, MQTT auto-discovers automatically via Supervisor.
> - Advanced options (`web_password`, `auth_bypass_hosts`, `auth_bypass_hosts_only`, `scanner_device`, `cosori_address`, custom `mqtt_*`, guardrails, `log_level`) are tucked under **"Show unused optional configuration options"** on the Configuration tab.

### Option 2: Standalone Docker Compose (Linux / Raspberry Pi / Proxmox LXC)

```bash
git clone https://github.com/C0NN0RAD0/cosori-smartsync.git
cd cosori-smartsync
cp .env.example .env
# Edit SPARKY_URL, SPARKY_TOKEN, and optionally MQTT_HOST / SCANNER_DEVICE
docker compose up -d --build
```

The container uses `network_mode: host` and mounts `/var/run/dbus:/var/run/dbus:ro` for BlueZ BLE access.

### Option 3: Bare-Metal Linux (`systemd`)

```bash
sudo cp systemd/cosori-smartsync.service /etc/systemd/system/
# Edit paths / User / SupplementaryGroups if not installing in /opt/cosori-smartsync
sudo systemctl daemon-reload
sudo systemctl enable --now cosori-smartsync
```

### Option 4: Local Development / macOS

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Set `SPARKY_URL`, `SPARKY_TOKEN`, and **`COSORI_MAC`** (required on macOS because CoreBluetooth hides real Bluetooth MAC addresses behind random UUIDs), then test your hardware or run the bridge:

```bash
# Quick BLE two-way hardware test
.venv/bin/python test_hardware.py

# Run the full bridge service
.venv/bin/python service.py
```

- **Local Web UI:** `http://localhost:8000`
- **iPhone on same Wi-Fi:** `http://<your-ip>:8000` (*Share → Add to Home Screen*)
- **Terminal / USB HID scanner:** Type or scan a barcode and press Enter directly in the running terminal.

---

## Ways to Scan & Select Foods

### 1. Mobile Kitchen Web UI
Open **Cosori Scale** in the Home Assistant sidebar (Ingress) or `http://<host>:8000` directly. Shows live weight & stability badge, active food macros scaled in real time, **Recent / Top** foods, instant name search, barcode entry, meal-type override, and optional entry notes.

### 2. USB / 2.4GHz / Bluetooth HID Barcode Scanner (`evdev`)
On headless Linux (HAOS, Docker, Raspberry Pi, LXC), Cosori SmartSync reads keyboard-wedge scanners directly without needing a focused terminal:

- **Home Assistant App:** Set `scanner_device: auto` (or `/dev/input/by-id/...`) and `scanner_grab: true`.
- **Docker Compose:** Uncomment `/dev/input:/dev/input:ro` and `group_add: [input]` in [docker-compose.yml](docker-compose.yml), and set `SCANNER_DEVICE=auto` in `.env`.
- **Bare-metal Linux:** Set `SCANNER_DEVICE=auto` in `.env` and add the service user to the `input` group.

### 3. iOS Shortcuts

**Direct to Bridge (`POST /scan`):**
1. **Scan QR/Barcode**
2. **Get Contents of URL**
   - URL: `http://<bridge-ip>:8000/scan`
   - Method: `POST`
   - Headers: `Content-Type: application/json` *(add `Authorization: Bearer <WEB_PASSWORD>` if password auth is enabled)*
   - Body (JSON): `{"barcode": <Scanned Value>}`
3. **Show Notification** with `food.name` (`Get Dictionary Value` → `food` → `name`).

> Prefer not to expose port `8000`? Have your iOS Shortcut call Home Assistant's Companion app to publish the scanned barcode to `cosori_smartsync/command/scan` (or set the `Scan Barcode` text entity) over MQTT instead.

### 4. Home Assistant MQTT Integration

Automatically enabled on HAOS when Mosquitto is installed (or set `MQTT_HOST` in `.env`). Home Assistant discovers a **Cosori Smart Nutrition Scale** device with **7 entities**:

| Entity | Type | Details |
| --- | --- | --- |
| **Connected** | `binary_sensor` | `ON` / `OFF` (stays `OFF` until VSV3 handshake completes) |
| **Weight** | `sensor` | Live grams (`g`), attributes: `unit`, `stable` |
| **Battery** | `sensor` | Scale battery `%` (diagnostic) |
| **Active Food** | `sensor` | Food name, attributes: `meal_type`, `brand`, `source`, `barcode`, `per_100g` |
| **Last Logged** | `sensor` | e.g. `28.0g Oat Drink`, attributes: `status`, `food`, `weight_g`, `meal_type`, `timestamp` |
| **Scan Barcode** | `text` | Submit a barcode from any HA dashboard or `text.set_value` |
| **Clear Food** | `button` | One-tap clear of the active food on the scale |

**MQTT Command Topics** *(surrounding quotes from HA's UI are stripped automatically):*
- `cosori_smartsync/command/scan` — plain barcode (`7394376616037`) or JSON (`{"barcode": "...", "meal_type": "Lunch", "notes": "..."}`)
- `cosori_smartsync/command/select` — SparkyFitness `food_id` or JSON (`{"food_id": "...", "meal_type": "Dinner", "notes": "..."}`)
- `cosori_smartsync/command/clear` — clears active food on the scale

**Example HA Announcement Automation:**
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

---

## Security & Access Control

Home Assistant Ingress (`172.30.32.2` with a non-empty `X-Ingress-Path` header) is **always bypassed automatically** so you are never prompted twice inside Home Assistant (spoofed `X-Ingress-Path` headers from other IPs are rejected).

| Mode | Settings | Unlisted Client Behavior |
| --- | --- | --- |
| **Open (Default)** | `WEB_PASSWORD=""`, `AUTH_BYPASS_HOSTS_ONLY=false` | Allowed directly (no prompt) |
| **Password + Optional Bypass** | `WEB_PASSWORD="..."`, optional `AUTH_BYPASS_HOSTS` | Dark-mode login screen (30-day signed `HttpOnly` cookie) on `GET /`; `401` on API. Supports `Authorization: Bearer`, `X-API-Key`, and HTTP Basic Auth. |
| **Allowlist-Only (No Password Needed)** | `AUTH_BYPASS_HOSTS_ONLY=true`, `AUTH_BYPASS_HOSTS="..."` | **`403 Forbidden`** with an empty body on `GET /` (nothing rendered, even with spoofed headers or passwords). Leave `AUTH_BYPASS_HOSTS` blank to restrict strictly to HA Ingress. |

`AUTH_BYPASS_HOSTS` accepts comma/whitespace-separated IPs, CIDRs (e.g. `192.168.1.0/24`), or hostnames (DNS-cached for 60s; fails closed on lookup errors).

---

## HTTP API

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Mobile-first kitchen web UI (or dark-mode login page when `WEB_PASSWORD` is set) |
| `GET` | `/status` | Live scale state, active food, scaled macros, `dry_run`, MQTT, scanner, auth, and `last_event` |
| `POST` | `/scan` | `{"barcode": "7394376616037", "meal_type": "Lunch", "notes": "..."}` (`meal_type` and `notes` optional) |
| `GET` | `/foods/quick?limit=10` | Recent and top foods from SparkyFitness |
| `GET` | `/foods/search?q=chicken&limit=15` | Search SparkyFitness foods by name |
| `POST` | `/select` | `{"food_id": "<uuid>", "meal_type": "Dinner", "notes": "..."}` — push a non-barcode food |
| `GET` | `/presets` | List built-in / saved quick-food presets (cached while scale sleeps) |
| `POST` | `/presets/refresh` | Re-read all preset slots from the connected scale (`0x4443`) |
| `POST` | `/presets/sync` | Push your top (and recent) SparkyFitness foods onto the scale preset slots (`0x4440`) |
| `POST` | `/presets/add` | `{"food_id": "<uuid>"}` — pin a SparkyFitness food to the scale's preset slots |
| `PUT` | `/presets/{slot_id}` | Edit a preset's name and per-100g macros (`calories_100g`, `carbs_100g`, `protein_100g`, `fat_100g`, `salt_100g`) |
| `POST` | `/presets/{slot_id}/move` | `{"direction": "up" \| "down"}` — reorder a preset slot |
| `POST` | `/presets/{slot_id}` | Select a scale preset by slot ID (optional `meal_type`, `notes`) |
| `DELETE` | `/presets/{slot_id}` | Remove a preset slot from the scale and rewrite remaining slots |
| `GET` | `/history` | List unsynced offline weighings (`0x4446`); pass `?include_synced=true` to include handled records |
| `POST` | `/history/refresh` | Re-query offline history from the connected scale and auto-sync new records |
| `POST` | `/history/sync` | Log all unsynced offline weighings in chronological order |
| `POST` | `/history/{record_key}/log` | Log a specific offline weighing with its original date/time (optional `meal_type`, `notes`) |
| `POST` | `/history/{record_key}/dismiss` | Mark an offline weighing as dismissed without logging it |
| `GET` | `/profiles` | List configured household profiles and active user (API keys omitted) |
| `POST` | `/profiles/select` | `{"profile": "alice"}` — switch active SparkyFitness profile by ID, name, or code |
| `GET` | `/profiles/cards` | Printable sheet of **Code 128B** profile barcode stickers (`PROFILE:<id>`) |
| `POST` | `/scale/standby` | `{"seconds": 300}` — set scale auto-sleep timeout (`0xA104`, 30–1800s) |
| `POST` | `/scale/unit` | `{"unit": "g"}` — switch display unit (`g`, `oz`, `lb:oz`, `mL water`, `mL milk`) |
| `POST` | `/scale/unit-config` | `{"mask": 127}` or `{"units": ["g", "oz"]}` — set enabled unit bitmask (`0x4102`) |
| `POST` | `/clear` | Clear active food and exit nutrition-display mode on the scale |
| `POST` | `/auth/login` | `{"password": "..."}` — issue a signed 30-day `HttpOnly` session cookie |
| `POST` | `/auth/logout` | Clear the session cookie |

---

## Configuration (Environment Variables)

All settings work via `.env` / environment variables in standalone mode, and map cleanly to Home Assistant app options in [config.yaml](cosori_smartsync/config.yaml).

### SparkyFitness
| Variable | Default | Description |
| --- | --- | --- |
| `SPARKY_URL` | *(required)* | SparkyFitness base URL (with or without `/api`) |
| `SPARKY_TOKEN` | *(required)* | SparkyFitness API key (`x-api-key`) |
| `SPARKY_VERIFY_SSL` | `true` | Set `false` for self-signed LAN certs |
| `SPARKY_BARCODE_PROVIDER_ID` | *(unset)* | Optional UUID of a specific barcode provider |

### Scale BLE & Guardrails
| Variable | Default | Description |
| --- | --- | --- |
| `COSORI_ADDRESS` | *(auto-scan)* | Optional BLE address / macOS UUID to pin one of multiple scales |
| `COSORI_MAC` | *(unset)* | Real 6-byte MAC fallback (auto-extracted from BLE manufacturer data `0x06D0` on macOS & Linux) |
| `DRY_RUN` | `true` | Log what would be posted without writing to SparkyFitness |
| `DEFAULT_MEAL_TYPE` | `auto` | `auto` (time-of-day) or fixed name (`Breakfast`, `Lunch`, `Dinner`, `Snacks`) |
| `ENTRY_NOTE` | `Logged via Cosori Smart Scale` | Default note attached to entries (set empty to omit) |
| `MIN_WEIGHT_G` | `1.0` | Reject tick confirmations below this weight |
| `STALE_READING_SECONDS` | `10.0` | Reject tick confirmations older than this |
| `TICK_DEBOUNCE_SECONDS` | `2.0` | Ignore rapid repeat ticks inside this window |
| `RECONNECT_DELAY_SECONDS` | `3.0` | Retry delay after BLE errors |
| `AUTO_SYNC_OFFLINE_HISTORY` | `true` | Automatically log new offline preset weighings (`0x4446`) after initial checkpoint |
| `STATE_FILE` | *(auto)* | Path for offline history deduplication state (`/data/cosori_state.json` in HA, `.cosori_state.json` locally) |
| `SCALE_STANDBY_SECONDS` | *(unset)* | Optional auto-sleep timeout (`30..1800` s) pushed to the scale on connect |
| `PROFILES_JSON` / `PROFILES_FILE` | *(unset)* | Optional household profiles (`[{"name": "Alice", "sparky_token": "..."}]`) |
| `PROFILE_AUTO_REVERT_MINUTES` | `0` | Minutes idle before reverting to the default profile (`0` disables) |

### Barcode Input, HTTP & Security
| Variable | Default | Description |
| --- | --- | --- |
| `ENABLE_STDIN` | `true` | Listen for barcodes on terminal `stdin` (`false` in Docker/HA) |
| `SCANNER_DEVICE` | *(disabled)* | Linux `evdev` HID scanner (`auto` or `/dev/input/by-id/...`) |
| `SCANNER_GRAB` | `true` | Exclusively grab the `evdev` scanner device |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | HTTP bind address and port |
| `LOG_LEVEL` | `INFO` | Set `DEBUG` for BLE diagnostics and `GET /status` access logs |
| `WEB_PASSWORD` | *(disabled)* | Optional password for WebUI & HTTP API |
| `AUTH_BYPASS_HOSTS` | *(unset)* | Comma-separated IPs, CIDRs, or hostnames exempt from auth |
| `AUTH_BYPASS_HOSTS_ONLY` | `false` | Return `403 Forbidden` (no UI) to clients outside `AUTH_BYPASS_HOSTS` / HA Ingress |

### MQTT / Home Assistant Discovery
| Variable | Default | Description |
| --- | --- | --- |
| `MQTT_HOST` | *(disabled)* | MQTT broker hostname (auto-discovered via Supervisor in HAOS) |
| `MQTT_PORT` | `1883` | MQTT broker port |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | *(unset)* | Optional MQTT credentials |
| `MQTT_PREFIX` | `cosori_smartsync` | Base MQTT topic prefix |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | HA MQTT discovery prefix |
| `MQTT_WEIGHT_THROTTLE_SECONDS` | `0.5` | Throttle interval for unsettled live weight updates |

---

## Architecture

| File | Responsibility |
| --- | --- |
| `cosori_smartsync/scale_client.py` | Pure `bleak` + `cryptography` async VSV3 BLE client (framing, checksum, DH + AES-128-CBC handshake, readiness guard, 20B-chunked `0x4444` streaming, tick callback). Accepts a MAC string or Bleak `BLEDevice`. |
| `cosori_smartsync/sparky_client.py` | Pure `httpx` async REST client for SparkyFitness (`x-api-key`, barcode lookup, search/recent/top foods, auto-caching via `POST /api/foods`, unit-matched `POST /api/food-entries`). |
| `cosori_smartsync/mqtt_bridge.py` | Optional async MQTT bridge (`aiomqtt`) with HA auto-discovery (7 entities), smart weight throttling, quote stripping, and `command/scan`/`select`/`clear`. |
| `cosori_smartsync/scanner.py` | Optional Linux `evdev` HID barcode scanner listener (`auto` discovery + keycode decoder). |
| `cosori_smartsync/auth.py` | Optional password auth (HMAC `HttpOnly` cookie, Bearer, `X-API-Key`, Basic), spoof-proof HA Ingress bypass, IP/CIDR/DNS bypass, and `AUTH_BYPASS_HOSTS_ONLY` mode. |
| `cosori_smartsync/service.py` | Thin FastAPI orchestrator tying BLE, SparkyFitness, MQTT, `evdev`/`stdin` inputs, auth middleware, and guardrails together. |
| `cosori_smartsync/run.py` | Unified container entrypoint: loads `/data/options.json` + Supervisor MQTT credentials in HAOS, or `.env` in standalone Docker. |
| `cosori_smartsync/ui.html` | Single-file, zero-CDN mobile-first kitchen web UI using relative URLs for HA Ingress compatibility. |
| `cosori_smartsync/config.yaml` / `Dockerfile` | Home Assistant App manifest and multi-arch (`amd64`, `aarch64`, `armv7`) image shared with `docker-compose.yml`. |
| `cosori_smartsync/translations/en.yaml` | Human-readable option labels and descriptions for the Home Assistant UI. |
| `service.py` / `test_hardware.py` | Root launcher shim and standalone BLE hardware verification CLI. |
| `docker-compose.yml` / `systemd/` | Standalone Linux Docker Compose and bare-metal `systemd` templates. |

---

## Troubleshooting

- **Can't see optional settings in Home Assistant (`web_password`, `auth_bypass_hosts_only`, `scanner_device`, `cosori_address`):** Toggle **"Show unused optional configuration options"** at the bottom of the app's **Configuration** tab.
- **How to find your scale's MAC address (for macOS or pinning multiple scales):** Check the app's **Log** tab after turning on the scale for `VSV3 handshake complete for XX:XX:XX:XX:XX:XX`, or check **Settings → Devices & Services → Bluetooth → Advertisement Monitor** in HA (or **nRF Connect** on Android).
- **Scale shows connected, but nothing is logged in SparkyFitness:** Check that `DRY_RUN=false` (`dry_run: false` in HA).
- **Self-signed HTTPS error talking to SparkyFitness:** Set `SPARKY_VERIFY_SSL=false` (`sparky_verify_ssl: false` in HA).
- **Need verbose BLE or `/status` request logs:** Set `LOG_LEVEL=DEBUG` (`log_level: DEBUG` in HA).

---

## Protocol Notes (VeSync VSV3)

- Custom GATT service `0xFFF0` (`0xFFF1` Notify, `0xFFF2` Write) with `0xA5` outer framing and additive complement checksum (`sum(frame) & 0xFF == 0xFF`).
- Handshake: `0x4201` (16-bit Diffie-Hellman key exchange → `K1 = SHA256(str(shared) + "," + reversed_mac)[:16]`), followed by `0x4202` (AES-128-CBC/PKCS7 session IV bind).
- Telemetry & control: `0xA187` (live weight/unit/stable), `0x444C` (foreground display mode), `0x4444` (UTF-8 name capped to 20 bytes + 11 × `uint24 LE` nutrients in tenths, sodium in mg, streamed at ~6.6 Hz in 20-byte chunks), `0x4443` / `0x4440` (read/write built-in quick-food preset pages in 20-byte chunks), `0x444A` (physical `SET`/tick, `LEFT`, `RIGHT` buttons).
