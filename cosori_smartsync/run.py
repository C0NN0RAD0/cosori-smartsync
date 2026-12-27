"""Unified container entrypoint for Home Assistant App and standalone Docker.

When running as a Home Assistant App (Add-on), Supervisor mounts options at
`/data/options.json` and exposes optional MQTT service credentials at
`http://supervisor/services/mqtt`. In standalone Docker mode those are absent,
so configuration comes directly from environment variables / `.env`.
"""

from __future__ import annotations

from collections.abc import MutableMapping
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx

_LOGGER = logging.getLogger(__name__)
HA_OPTIONS_PATH = Path("/data/options.json")
SUPERVISOR_MQTT_URL = "http://supervisor/services/mqtt"

_DIRECT_OPTION_MAP: tuple[tuple[str, str], ...] = (
    ("sparky_url", "SPARKY_URL"),
    ("sparky_token", "SPARKY_TOKEN"),
    ("sparky_verify_ssl", "SPARKY_VERIFY_SSL"),
    ("sparky_barcode_provider_id", "SPARKY_BARCODE_PROVIDER_ID"),
    ("cosori_address", "COSORI_ADDRESS"),
    ("cosori_mac", "COSORI_MAC"),
    ("dry_run", "DRY_RUN"),
    ("default_meal_type", "DEFAULT_MEAL_TYPE"),
    ("entry_note", "ENTRY_NOTE"),
    ("min_weight_g", "MIN_WEIGHT_G"),
    ("stale_reading_seconds", "STALE_READING_SECONDS"),
    ("tick_debounce_seconds", "TICK_DEBOUNCE_SECONDS"),
    ("reconnect_delay_seconds", "RECONNECT_DELAY_SECONDS"),
    ("scale_standby_seconds", "SCALE_STANDBY_SECONDS"),
    ("profile_auto_revert_minutes", "PROFILE_AUTO_REVERT_MINUTES"),
    ("profiles_json", "PROFILES_JSON"),
    ("auto_sync_offline_history", "AUTO_SYNC_OFFLINE_HISTORY"),
    ("scanner_device", "SCANNER_DEVICE"),
    ("scanner_grab", "SCANNER_GRAB"),
    ("web_password", "WEB_PASSWORD"),
    ("auth_bypass_hosts", "AUTH_BYPASS_HOSTS"),
    ("auth_bypass_hosts_only", "AUTH_BYPASS_HOSTS_ONLY"),
    ("log_level", "LOG_LEVEL"),
    ("mqtt_prefix", "MQTT_PREFIX"),
    ("mqtt_discovery_prefix", "MQTT_DISCOVERY_PREFIX"),
    ("mqtt_weight_throttle_seconds", "MQTT_WEIGHT_THROTTLE_SECONDS"),
)


def _to_env_str(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def apply_ha_options(
    options: dict[str, Any],
    *,
    supervisor_mqtt: dict[str, Any] | None = None,
    env: MutableMapping[str, str] | None = None,
) -> dict[str, str]:
    """Map Home Assistant `options.json` values into service environment vars.

    Returns the dict of environment variable updates applied (and writes them
    directly into `env` when provided, or a new dict when omitted).
    """
    target: MutableMapping[str, str] = env if env is not None else {}
    applied: dict[str, str] = {}

    def _set(key: str, value: Any) -> None:
        sval = _to_env_str(value)
        target[key] = sval
        applied[key] = sval

    for opt_key, env_key in _DIRECT_OPTION_MAP:
        if opt_key in options:
            _set(env_key, options[opt_key])

    if isinstance(options.get("profiles"), list) and options["profiles"]:
        _set("PROFILES_JSON", json.dumps(options["profiles"]))

    # Handle MQTT explicitly so mqtt_enabled=false overrides any stray env var
    mqtt_enabled = bool(options.get("mqtt_enabled", True))
    explicit_host = _to_env_str(options.get("mqtt_host")).strip()

    if not mqtt_enabled:
        _set("MQTT_HOST", "")
    elif explicit_host:
        _set("MQTT_HOST", explicit_host)
        if "mqtt_port" in options and options["mqtt_port"] is not None:
            _set("MQTT_PORT", options["mqtt_port"])
        if "mqtt_username" in options:
            _set("MQTT_USERNAME", options["mqtt_username"])
        if "mqtt_password" in options:
            _set("MQTT_PASSWORD", options["mqtt_password"])
    elif supervisor_mqtt and supervisor_mqtt.get("host"):
        _set("MQTT_HOST", supervisor_mqtt["host"])
        if supervisor_mqtt.get("port") is not None:
            _set("MQTT_PORT", supervisor_mqtt["port"])
        _set("MQTT_USERNAME", supervisor_mqtt.get("username") or "")
        _set("MQTT_PASSWORD", supervisor_mqtt.get("password") or "")
    else:
        _set("MQTT_HOST", "")

    _set("ENABLE_STDIN", False)
    return applied


def fetch_supervisor_mqtt(token: str | None = None) -> dict[str, Any] | None:
    """Query Home Assistant Supervisor for auto-discovered MQTT credentials."""
    sup_token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if not sup_token:
        return None
    try:
        resp = httpx.get(
            SUPERVISOR_MQTT_URL,
            headers={"Authorization": f"Bearer {sup_token}"},
            timeout=5.0,
        )
        if resp.status_code != 200:
            _LOGGER.info(
                "Supervisor MQTT service unavailable (HTTP %s); skipping auto-discovery",
                resp.status_code,
            )
            return None
        payload = resp.json()
        data = payload.get("data")
        return data if isinstance(data, dict) else None
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Could not query Supervisor MQTT service: %s", err)
        return None


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if HA_OPTIONS_PATH.exists():
        _LOGGER.info("Loading Home Assistant app options from %s", HA_OPTIONS_PATH)
        options = json.loads(HA_OPTIONS_PATH.read_text(encoding="utf-8"))

        supervisor_mqtt: dict[str, Any] | None = None
        mqtt_enabled = bool(options.get("mqtt_enabled", True))
        mqtt_host = _to_env_str(options.get("mqtt_host")).strip()
        if mqtt_enabled and not mqtt_host:
            supervisor_mqtt = fetch_supervisor_mqtt()
            if supervisor_mqtt and supervisor_mqtt.get("host"):
                _LOGGER.info(
                    "Auto-discovered MQTT broker from Supervisor: %s:%s",
                    supervisor_mqtt.get("host"),
                    supervisor_mqtt.get("port", 1883),
                )

        apply_ha_options(options, supervisor_mqtt=supervisor_mqtt, env=os.environ)
        logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

    import service

    service.main()


if __name__ == "__main__":
    main()
