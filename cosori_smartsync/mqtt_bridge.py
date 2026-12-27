"""Optional async MQTT bridge & Home Assistant Auto-Discovery publisher.

Completely decoupled from BLE and SparkyFitness so it can be enabled solely by
setting ``MQTT_HOST`` in ``.env``. When ``MQTT_HOST`` is blank, ``MqttBridge``
is a safe no-op.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import datetime as dt
import json
import logging
import os
import time
from typing import Any

import aiomqtt

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class MqttConfig:
    """MQTT broker & Home Assistant discovery settings."""

    host: str = ""
    port: int = 1883
    username: str | None = None
    password: str | None = None
    prefix: str = "cosori_smartsync"
    discovery_prefix: str = "homeassistant"
    client_id: str = "cosori-smartsync"
    weight_throttle_seconds: float = 0.5
    reconnect_delay_seconds: float = 5.0

    @property
    def enabled(self) -> bool:
        return bool(self.host)

    @classmethod
    def from_env(cls) -> MqttConfig:
        return cls(
            host=os.environ.get("MQTT_HOST", "").strip(),
            port=int(os.environ.get("MQTT_PORT", "1883")),
            username=os.environ.get("MQTT_USERNAME", "").strip() or None,
            password=os.environ.get("MQTT_PASSWORD", "").strip() or None,
            prefix=os.environ.get("MQTT_PREFIX", "cosori_smartsync").strip()
            or "cosori_smartsync",
            discovery_prefix=(
                os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant").strip()
                or "homeassistant"
            ),
            client_id=os.environ.get("MQTT_CLIENT_ID", "cosori-smartsync").strip()
            or "cosori-smartsync",
            weight_throttle_seconds=float(
                os.environ.get("MQTT_WEIGHT_THROTTLE_SECONDS", "0.5")
            ),
            reconnect_delay_seconds=float(
                os.environ.get("MQTT_RECONNECT_DELAY_SECONDS", "5.0")
            ),
        )


def build_discovery_messages(
    prefix: str,
    discovery_prefix: str = "homeassistant",
    *,
    profile_names: Sequence[str] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Build Home Assistant MQTT Auto-Discovery payloads for the scale."""
    availability = {
        "availability_topic": f"{prefix}/availability",
        "payload_available": "online",
        "payload_not_available": "offline",
    }
    device = {
        "identifiers": [prefix],
        "name": "Cosori Smart Nutrition Scale",
        "manufacturer": "Cosori",
        "model": "CNS-R002S-S",
    }

    messages: list[tuple[str, dict[str, Any]]] = [
        (
            f"{discovery_prefix}/binary_sensor/{prefix}/connected/config",
            {
                "name": "Connected",
                "unique_id": f"{prefix}_connected",
                "state_topic": f"{prefix}/scale/connected",
                "device_class": "connectivity",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device": device,
                **availability,
            },
        ),
        (
            f"{discovery_prefix}/sensor/{prefix}/weight/config",
            {
                "name": "Weight",
                "unique_id": f"{prefix}_weight",
                "state_topic": f"{prefix}/scale/weight",
                "json_attributes_topic": f"{prefix}/scale/weight",
                "value_template": "{{ value_json.weight_g }}",
                "unit_of_measurement": "g",
                "device_class": "weight",
                "state_class": "measurement",
                "device": device,
                **availability,
            },
        ),
        (
            f"{discovery_prefix}/sensor/{prefix}/battery/config",
            {
                "name": "Battery",
                "unique_id": f"{prefix}_battery",
                "state_topic": f"{prefix}/scale/battery",
                "unit_of_measurement": "%",
                "device_class": "battery",
                "entity_category": "diagnostic",
                "device": device,
                **availability,
            },
        ),
        (
            f"{discovery_prefix}/sensor/{prefix}/rssi/config",
            {
                "name": "Signal Strength",
                "unique_id": f"{prefix}_rssi",
                "state_topic": f"{prefix}/scale/rssi",
                "unit_of_measurement": "dBm",
                "device_class": "signal_strength",
                "state_class": "measurement",
                "entity_category": "diagnostic",
                "device": device,
                **availability,
            },
        ),
        (
            f"{discovery_prefix}/sensor/{prefix}/active_food/config",
            {
                "name": "Active Food",
                "unique_id": f"{prefix}_active_food",
                "state_topic": f"{prefix}/food/active",
                "json_attributes_topic": f"{prefix}/food/active",
                "value_template": "{{ value_json.name }}",
                "icon": "mdi:food-apple",
                "device": device,
                **availability,
            },
        ),
        (
            f"{discovery_prefix}/sensor/{prefix}/last_logged/config",
            {
                "name": "Last Logged",
                "unique_id": f"{prefix}_last_logged",
                "state_topic": f"{prefix}/food/last_logged",
                "json_attributes_topic": f"{prefix}/food/last_logged",
                "value_template": "{{ value_json.summary }}",
                "icon": "mdi:check-circle-outline",
                "device": device,
                **availability,
            },
        ),
        (
            f"{discovery_prefix}/text/{prefix}/scan_barcode/config",
            {
                "name": "Scan Barcode",
                "unique_id": f"{prefix}_scan_barcode",
                "command_topic": f"{prefix}/command/scan",
                "state_topic": f"{prefix}/command/scan_state",
                "icon": "mdi:barcode-scan",
                "mode": "text",
                "device": device,
                **availability,
            },
        ),
        (
            f"{discovery_prefix}/button/{prefix}/clear_food/config",
            {
                "name": "Clear Food",
                "unique_id": f"{prefix}_clear_food",
                "command_topic": f"{prefix}/command/clear",
                "payload_press": "CLEAR",
                "icon": "mdi:close-circle-outline",
                "device": device,
                **availability,
            },
        ),
    ]

    if profile_names and len(profile_names) >= 2:
        messages.append(
            (
                f"{discovery_prefix}/select/{prefix}/active_profile/config",
                {
                    "name": "Active Profile",
                    "unique_id": f"{prefix}_active_profile",
                    "command_topic": f"{prefix}/command/profile",
                    "state_topic": f"{prefix}/profile/active",
                    "options": list(profile_names),
                    "icon": "mdi:account-switch",
                    "device": device,
                    **availability,
                },
            )
        )

    return messages


class MqttBridge:
    """Resilient async MQTT client with Home Assistant auto-discovery."""

    def __init__(
        self,
        config: MqttConfig,
        *,
        on_scan: Callable[..., Awaitable[Any]] | None = None,
        on_select: Callable[..., Awaitable[Any]] | None = None,
        on_clear: Callable[[], Awaitable[Any]] | None = None,
        on_profile: Callable[[str], Awaitable[Any]] | None = None,
        profile_names: Sequence[str] | None = None,
    ) -> None:
        self.config = config
        self._on_scan = on_scan
        self._on_select = on_select
        self._on_clear = on_clear
        self._on_profile = on_profile
        self._profile_names: list[str] = list(profile_names) if profile_names else []

        self._connected = False
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._outbox: asyncio.Queue[tuple[str, str, bool]] = asyncio.Queue(maxsize=64)
        self._retained_cache: dict[str, str] = {}

        # Smart weight throttling state
        self._last_weight_sent_mono: float = 0.0
        self._last_weight_key: tuple[float, bool] | None = None
        self._last_weight_stable: bool | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    def set_handlers(
        self,
        *,
        on_scan: Callable[..., Awaitable[Any]] | None = None,
        on_select: Callable[..., Awaitable[Any]] | None = None,
        on_clear: Callable[[], Awaitable[Any]] | None = None,
        on_profile: Callable[[str], Awaitable[Any]] | None = None,
        profile_names: Sequence[str] | None = None,
    ) -> None:
        if on_scan is not None:
            self._on_scan = on_scan
        if on_select is not None:
            self._on_select = on_select
        if on_clear is not None:
            self._on_clear = on_clear
        if on_profile is not None:
            self._on_profile = on_profile
        if profile_names is not None:
            self._profile_names = list(profile_names)

    async def start(self) -> None:
        if not self.config.enabled:
            return
        self._running = True
        self._task = asyncio.create_task(self._connection_loop())
        _LOGGER.info(
            "MQTT bridge enabled (%s:%d, prefix=%s)",
            self.config.host,
            self.config.port,
            self.config.prefix,
        )

    async def stop(self) -> None:
        self._running = False
        self._connected = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    # ------------------------------------------------------------------
    # Non-blocking Publish Helpers
    # ------------------------------------------------------------------
    def _enqueue(self, topic: str, payload: str, *, retain: bool) -> None:
        if retain:
            self._retained_cache[topic] = payload
        if not self.config.enabled:
            return
        item = (topic, payload, retain)
        if self._outbox.full():
            try:
                self._outbox.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._outbox.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def publish_scale_connected(self, connected: bool) -> None:
        self._enqueue(
            f"{self.config.prefix}/scale/connected",
            "ON" if connected else "OFF",
            retain=True,
        )

    def publish_weight(self, weight_g: float, unit: str, stable: bool) -> bool:
        """Publish weight with smart throttling; returns True if queued."""
        rounded = round(float(weight_g), 1)
        key = (rounded, bool(stable))
        if key == self._last_weight_key:
            return False

        now = time.monotonic()
        force = (
            self._last_weight_stable is None
            or stable != self._last_weight_stable
            or rounded == 0.0
        )
        if not force and (now - self._last_weight_sent_mono) < self.config.weight_throttle_seconds:
            return False

        self._last_weight_key = key
        self._last_weight_stable = bool(stable)
        self._last_weight_sent_mono = now

        payload = json.dumps(
            {"weight_g": rounded, "unit": unit, "stable": bool(stable)}
        )
        self._enqueue(f"{self.config.prefix}/scale/weight", payload, retain=False)
        return True

    def publish_battery(self, percent: int) -> None:
        self._enqueue(
            f"{self.config.prefix}/scale/battery",
            str(int(percent)),
            retain=True,
        )

    def publish_rssi(self, rssi: int) -> None:
        self._enqueue(
            f"{self.config.prefix}/scale/rssi",
            str(int(rssi)),
            retain=True,
        )

    def publish_active_profile(self, profile_name: str) -> None:
        self._enqueue(
            f"{self.config.prefix}/profile/active",
            str(profile_name),
            retain=True,
        )

    def publish_active_food(
        self,
        food_summary: dict[str, Any] | None,
        meal_type: str | None = None,
    ) -> None:
        if food_summary is None:
            body: dict[str, Any] = {"name": "None", "meal_type": None}
        else:
            body = {
                "name": food_summary.get("name") or "Unknown",
                "meal_type": meal_type,
                "brand": food_summary.get("brand"),
                "source": food_summary.get("source"),
                "barcode": food_summary.get("barcode"),
                "per_100g": food_summary.get("per_100g"),
            }
        self._enqueue(
            f"{self.config.prefix}/food/active",
            json.dumps(body),
            retain=True,
        )

    def publish_last_logged(self, event: dict[str, Any]) -> None:
        food = str(event.get("food") or "")
        weight = round(float(event.get("weight_g") or 0.0), 1)
        meal = event.get("meal_type")
        status = str(event.get("status") or "logged")
        prefix = "[DRY RUN] " if status == "dry_run" else ""
        summary = f"{prefix}{weight:.1f}g {food}".strip()
        body = {
            "summary": summary[:250],
            "status": status,
            "food": food,
            "weight_g": weight,
            "meal_type": meal,
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        self._enqueue(
            f"{self.config.prefix}/food/last_logged",
            json.dumps(body),
            retain=True,
        )

    # ------------------------------------------------------------------
    # Inbound Commands
    # ------------------------------------------------------------------
    @staticmethod
    def _unquote_scalar(raw: str) -> str:
        clean = (raw or "").strip()
        if len(clean) >= 2 and clean[0] == '"' and clean[-1] == '"':
            try:
                parsed = json.loads(clean)
                if isinstance(parsed, str):
                    return parsed.strip()
            except json.JSONDecodeError:
                pass
            return clean[1:-1].strip()
        if len(clean) >= 2 and clean[0] == "'" and clean[-1] == "'":
            return clean[1:-1].strip()
        return clean

    async def handle_incoming_message(self, topic: str, payload: str) -> None:
        base = f"{self.config.prefix}/command"
        clean = (payload or "").strip()

        if topic == f"{base}/clear":
            if self._on_clear is not None:
                await self._on_clear()
            return

        if topic == f"{base}/profile":
            if not clean or self._on_profile is None:
                return
            await self._on_profile(self._unquote_scalar(clean))
            return

        if topic == f"{base}/scan":
            if not clean or self._on_scan is None:
                return
            if clean.startswith("{"):
                data = json.loads(clean)
                barcode = self._unquote_scalar(str(data.get("barcode") or ""))
                if not barcode:
                    return
                await self._on_scan(
                    barcode,
                    meal_type=data.get("meal_type"),
                    notes=data.get("notes"),
                )
            else:
                barcode = self._unquote_scalar(clean)
                if not barcode:
                    return
                await self._on_scan(barcode)
            self._enqueue(f"{base}/scan_state", barcode, retain=False)
            return

        if topic == f"{base}/select":
            if not clean or self._on_select is None:
                return
            if clean.startswith("{"):
                data = json.loads(clean)
                food_id = self._unquote_scalar(str(data.get("food_id") or ""))
                if not food_id:
                    return
                await self._on_select(
                    food_id,
                    meal_type=data.get("meal_type"),
                    notes=data.get("notes"),
                )
            else:
                food_id = self._unquote_scalar(clean)
                if not food_id:
                    return
                await self._on_select(food_id)

    # ------------------------------------------------------------------
    # Broker Connection Loop
    # ------------------------------------------------------------------
    async def _connection_loop(self) -> None:
        availability_topic = f"{self.config.prefix}/availability"
        will = aiomqtt.Will(topic=availability_topic, payload="offline", retain=True)

        while self._running:
            try:
                async with aiomqtt.Client(
                    hostname=self.config.host,
                    port=self.config.port,
                    username=self.config.username,
                    password=self.config.password,
                    identifier=self.config.client_id,
                    will=will,
                ) as client:
                    self._connected = True
                    _LOGGER.info("Connected to MQTT broker %s:%d", self.config.host, self.config.port)

                    await client.publish(availability_topic, "online", retain=True)
                    for disc_topic, disc_payload in build_discovery_messages(
                        self.config.prefix,
                        self.config.discovery_prefix,
                        profile_names=self._profile_names or None,
                    ):
                        await client.publish(disc_topic, json.dumps(disc_payload), retain=True)

                    for topic, cached_payload in list(self._retained_cache.items()):
                        await client.publish(topic, cached_payload, retain=True)

                    await client.subscribe(f"{self.config.prefix}/command/#")

                    sender = asyncio.create_task(self._drain_outbox(client))
                    receiver = asyncio.create_task(self._listen_commands(client))
                    try:
                        done, pending = await asyncio.wait(
                            {sender, receiver},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                        for t in done:
                            t.result()
                    finally:
                        sender.cancel()
                        receiver.cancel()
            except asyncio.CancelledError:
                break
            except Exception as err:  # noqa: BLE001
                detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                _LOGGER.warning(
                    "MQTT connection failed (%s); retrying in %.1fs",
                    detail,
                    self.config.reconnect_delay_seconds,
                )
            finally:
                self._connected = False

            if self._running:
                await asyncio.sleep(self.config.reconnect_delay_seconds)

    async def _drain_outbox(self, client: aiomqtt.Client) -> None:
        while True:
            topic, payload, retain = await self._outbox.get()
            await client.publish(topic, payload, retain=retain)

    async def _listen_commands(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            topic = str(message.topic)
            raw_payload = message.payload
            text = (
                raw_payload.decode("utf-8", "replace")
                if isinstance(raw_payload, (bytes, bytearray))
                else str(raw_payload)
            )
            try:
                await self.handle_incoming_message(topic, text)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error handling MQTT command %s: %s", topic, err)
