"""FastAPI bridge service connecting the Cosori Smart Nutrition Scale to SparkyFitness.

Exposes:
- GET  /status  : Live scale state, active food, dry-run flag, and last event.
- POST /scan    : Look up a barcode via SparkyFitness and push macros to the scale.
- POST /clear   : Clear the active food context from the scale display.

Also runs:
- An optional background BLE reconnect loop (`CosoriScaleClient`).
- An optional `stdin` barcode listener for testing on macOS or USB/HID scanners.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
import datetime as dt
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from auth import LOGIN_HTML, AuthConfig, AuthManager
from mqtt_bridge import MqttBridge, MqttConfig
from profiles import (
    UserProfile,
    load_profiles,
    match_profile_barcode,
    render_profile_cards_html,
)
from scale_client import (
    ALL_UNITS_MASK,
    CosoriNotConnectedError,
    CosoriScaleClient,
    CosoriScaleError,
    Measurement,
    NutritionValues,
    OfflineHistoryRecord,
    ScalePreset,
    UNIT_BITMASK_BITS,
)
from scanner import EvdevScanner, ScannerConfig
from sparky_client import SparkyClient, SparkyError, SparkyFood

_LOGGER = logging.getLogger(__name__)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def infer_meal_type(now: dt.datetime | None = None) -> str:
    """Choose a default SparkyFitness meal type from the local hour."""
    hour = (now or dt.datetime.now().astimezone()).hour
    if hour < 11:
        return "Breakfast"
    if 11 <= hour < 15:
        return "Lunch"
    if 17 <= hour < 21:
        return "Dinner"
    return "Snacks"


@dataclass(slots=True)
class BridgeConfig:
    """Runtime configuration loaded from environment variables / `.env`."""

    sparky_url: str = ""
    sparky_token: str = ""
    sparky_verify_ssl: bool = True
    sparky_barcode_provider_id: str | None = None
    cosori_address: str | None = None
    cosori_mac: str | None = None
    dry_run: bool = True
    default_meal_type: str = "auto"
    entry_note: str = "Logged via Cosori Smart Scale"
    min_weight_g: float = 1.0
    stale_reading_seconds: float = 10.0
    tick_debounce_seconds: float = 2.0
    reconnect_delay_seconds: float = 3.0
    scale_standby_seconds: int | None = None
    profile_auto_revert_minutes: float = 0.0
    auto_sync_offline_history: bool = True
    state_file: str | None = None
    enable_stdin: bool = True
    host: str = "0.0.0.0"
    port: int = 8000

    @classmethod
    def from_env(cls) -> BridgeConfig:
        load_dotenv()
        standby_raw = os.environ.get("SCALE_STANDBY_SECONDS", "").strip()
        standby_val = int(standby_raw) if standby_raw else None
        return cls(
            sparky_url=os.environ.get("SPARKY_URL", "").strip(),
            sparky_token=os.environ.get("SPARKY_TOKEN", "").strip(),
            sparky_verify_ssl=_parse_bool(os.environ.get("SPARKY_VERIFY_SSL"), True),
            sparky_barcode_provider_id=(
                os.environ.get("SPARKY_BARCODE_PROVIDER_ID", "").strip() or None
            ),
            cosori_address=os.environ.get("COSORI_ADDRESS", "").strip() or None,
            cosori_mac=os.environ.get("COSORI_MAC", "").strip() or None,
            dry_run=_parse_bool(os.environ.get("DRY_RUN"), True),
            default_meal_type=os.environ.get("DEFAULT_MEAL_TYPE", "auto").strip() or "auto",
            entry_note=(
                os.environ["ENTRY_NOTE"].strip()
                if "ENTRY_NOTE" in os.environ
                else "Logged via Cosori Smart Scale"
            ),
            min_weight_g=float(os.environ.get("MIN_WEIGHT_G", "1.0")),
            stale_reading_seconds=float(os.environ.get("STALE_READING_SECONDS", "10.0")),
            tick_debounce_seconds=float(os.environ.get("TICK_DEBOUNCE_SECONDS", "2.0")),
            reconnect_delay_seconds=float(os.environ.get("RECONNECT_DELAY_SECONDS", "3.0")),
            scale_standby_seconds=standby_val,
            profile_auto_revert_minutes=float(
                os.environ.get("PROFILE_AUTO_REVERT_MINUTES", "0") or "0"
            ),
            auto_sync_offline_history=_parse_bool(
                os.environ.get("AUTO_SYNC_OFFLINE_HISTORY"),
                True,
            ),
            state_file=os.environ.get("STATE_FILE", "").strip() or None,
            enable_stdin=_parse_bool(os.environ.get("ENABLE_STDIN"), True),
            host=os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=int(os.environ.get("PORT", "8000")),
        )


def _default_state_path() -> Path:
    data_dir = Path("/data")
    if data_dir.is_dir() and os.access(data_dir, os.W_OK):
        return data_dir / "cosori_state.json"
    return Path(__file__).resolve().parent.parent / ".cosori_state.json"


def _sparky_food_to_preset(slot_id: int, food: SparkyFood) -> ScalePreset:
    per100 = food.to_per_100g()
    return ScalePreset(
        slot_id=slot_id,
        name=food.name,
        reference_weight_g=100.0,
        nutrition=NutritionValues(
            calories_kcal=per100["calories_100g"],
            protein_g=per100["protein_100g"],
            total_fat_g=per100["fat_100g"],
            saturated_fat_g=per100["saturated_fat_100g"],
            trans_fat_g=per100["trans_fat_100g"],
            total_carbs_g=per100["carbs_100g"],
            dietary_fiber_g=per100["fiber_100g"],
            sugars_g=per100["sugars_100g"],
            cholesterol_mg=per100["cholesterol_mg_100g"],
            sodium_mg=per100["sodium_mg_100g"],
            iron_mg=per100["iron_mg_100g"],
        ),
    )


class BridgeOrchestrator:
    """Coordinates barcode lookups, scale display updates, and tick confirmations."""

    def __init__(
        self,
        sparky: SparkyClient,
        config: BridgeConfig,
        *,
        scale: CosoriScaleClient | Any | None = None,
        mqtt: MqttBridge | None = None,
        scanner: EvdevScanner | None = None,
        profiles: Sequence[UserProfile] | None = None,
        auto_connect: bool = True,
    ) -> None:
        self.sparky = sparky
        self.config = config
        self.scale: Any | None = scale
        self.mqtt = mqtt
        self.scanner = scanner
        self._auto_connect = auto_connect

        self._profiles: list[UserProfile] = list(profiles) if profiles is not None else []
        self._profile_clients: dict[str, SparkyClient] = {}
        self._default_profile_id: str | None = self._profiles[0].id if self._profiles else None
        self._active_profile_id: str | None = self._default_profile_id
        self._profile_last_activity_mono: float = time.monotonic()

        if self.mqtt is not None:
            self.mqtt.set_handlers(
                on_scan=self.handle_barcode,
                on_select=self.select_food,
                on_clear=self.clear_active_food,
                on_profile=self.select_profile,
                profile_names=[p.name for p in self._profiles],
            )
        if self.scanner is not None:
            self.scanner.set_handler(self._handle_scanner_barcode)

        self.active_food: SparkyFood | None = None
        self.active_meal_type: str | None = None
        self.active_notes: str | None = None
        self.last_event: dict[str, Any] | None = None
        self._last_confirmed_tick_monotonic: float | None = None
        self._cached_presets: list[ScalePreset] = []
        self._cached_offline_history: list[OfflineHistoryRecord] = []
        self._state_path = Path(config.state_file) if config.state_file else _default_state_path()
        self._last_offline_sync_epoch: int | None = None
        self._handled_history_keys: list[str] = []
        self._load_state()

        self._running = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._disconnect_event = asyncio.Event()

    async def start(self) -> None:
        """Start background BLE reconnect and stdin barcode listener tasks."""
        self._running = True
        _LOGGER.info(
            "Bridge started (DRY_RUN=%s, SPARKY_URL=%s)",
            self.config.dry_run,
            self.config.sparky_url,
        )
        if self._auto_connect:
            self._tasks.append(asyncio.create_task(self._scale_connection_loop()))
        if self.mqtt is not None and self.mqtt.config.enabled:
            await self.mqtt.start()
        if self.scanner is not None and self.scanner.config.enabled:
            await self.scanner.start()
        if self.config.enable_stdin and sys.stdin is not None and not sys.stdin.closed:
            self._tasks.append(asyncio.create_task(self._stdin_loop()))

    async def stop(self) -> None:
        """Stop background tasks and close BLE/HTTP clients cleanly."""
        self._running = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        if self.scale is not None:
            try:
                await self.scale.disconnect()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error disconnecting scale on shutdown", exc_info=True)

        if self.scanner is not None:
            await self.scanner.stop()

        if self.mqtt is not None:
            await self.mqtt.stop()

        closed: set[int] = {id(self.sparky)}
        for client in self._profile_clients.values():
            if id(client) not in closed:
                closed.add(id(client))
                try:
                    await client.close()
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Error closing profile SparkyClient", exc_info=True)
        await self.sparky.close()

    # ------------------------------------------------------------------
    # Multi-User Household Profiles
    # ------------------------------------------------------------------
    def _check_profile_auto_revert(self) -> None:
        minutes = self.config.profile_auto_revert_minutes
        if (
            minutes <= 0
            or self._default_profile_id is None
            or self._active_profile_id == self._default_profile_id
        ):
            return
        if (time.monotonic() - self._profile_last_activity_mono) >= (minutes * 60.0):
            self._active_profile_id = self._default_profile_id
            default_prof = self._profiles[0] if self._profiles else None
            if default_prof is not None:
                _LOGGER.info(
                    "Auto-reverted active profile to %r after %.1f min idle",
                    default_prof.name,
                    minutes,
                )
                if self.mqtt is not None:
                    self.mqtt.publish_active_profile(default_prof.name)

    def get_profiles(self) -> list[UserProfile]:
        return list(self._profiles)

    def active_profile(self) -> UserProfile | None:
        self._check_profile_auto_revert()
        if not self._profiles or self._active_profile_id is None:
            return None
        return next((p for p in self._profiles if p.id == self._active_profile_id), None)

    def _active_sparky(self) -> SparkyClient:
        prof = self.active_profile()
        if prof is None:
            return self.sparky
        if (
            prof.sparky_token == self.sparky.token
            and (prof.sparky_url is None or prof.sparky_url.rstrip("/") == self.config.sparky_url.rstrip("/"))
        ):
            return self.sparky
        client = self._profile_clients.get(prof.id)
        if client is None:
            client = SparkyClient(
                base_url=prof.sparky_url or self.config.sparky_url,
                token=prof.sparky_token,
                verify_ssl=self.config.sparky_verify_ssl,
                barcode_provider_id=self.config.sparky_barcode_provider_id,
            )
            self._profile_clients[prof.id] = client
        return client

    def _touch_profile_activity(self) -> None:
        self._profile_last_activity_mono = time.monotonic()

    def _default_meal_type(self) -> str:
        prof = self.active_profile()
        if prof and prof.default_meal_type:
            if prof.default_meal_type.lower() == "auto":
                return infer_meal_type()
            return prof.default_meal_type
        if self.config.default_meal_type.lower() == "auto":
            return infer_meal_type()
        return self.config.default_meal_type

    def _default_entry_note(self) -> str | None:
        prof = self.active_profile()
        if prof and prof.entry_note is not None:
            return prof.entry_note or None
        return self.config.entry_note or None

    async def select_profile(self, identifier: str) -> dict[str, Any]:
        """Switch active household profile by ID, display name, or barcode."""
        clean = (identifier or "").strip().strip('"').strip("'").strip()
        if not clean:
            raise ValueError("Profile identifier cannot be empty")
        lowered = clean.lower()
        match = next(
            (
                p
                for p in self._profiles
                if lowered in (p.id.lower(), p.name.lower(), p.effective_code.lower())
            ),
            None,
        )
        if match is None:
            return {"status": "not_found", "profile": clean}
        self._active_profile_id = match.id
        self._touch_profile_activity()
        if self.mqtt is not None:
            self.mqtt.publish_active_profile(match.name)
        result = {
            "status": "profile_switched",
            "profile": match.summary(),
        }
        self.last_event = result
        _LOGGER.info("Switched active profile to %r (%s)", match.name, match.id)
        return result

    # ------------------------------------------------------------------
    # Scale Hardware Settings (0xA104 / 0x4102 / 0xA182)
    # ------------------------------------------------------------------
    async def set_scale_standby(self, seconds: int) -> dict[str, Any]:
        scale = self._require_connected_scale()
        applied = await scale.set_standby_seconds(seconds)
        return {"status": "ok", "standby_seconds": applied}

    async def set_scale_unit(self, unit: str) -> dict[str, Any]:
        scale = self._require_connected_scale()
        applied = await scale.set_unit(unit)
        return {"status": "ok", "unit": applied}

    async def set_scale_unit_config(
        self,
        *,
        mask: int | None = None,
        units: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        scale = self._require_connected_scale()
        if mask is not None:
            unit_mask = int(mask)
        elif units is not None:
            unit_mask = 0
            lookup = {k.lower(): v for k, v in UNIT_BITMASK_BITS.items()}
            for name in units:
                bit = lookup.get((name or "").strip().lower())
                if bit is None:
                    raise ValueError(f"Unsupported unit {name!r}")
                unit_mask |= bit
        else:
            unit_mask = ALL_UNITS_MASK
        applied = await scale.set_unit_config(unit_mask)
        return {"status": "ok", "unit_mask": applied}

    async def _activate_food(
        self,
        food: SparkyFood,
        meal_type: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        resolved_meal = meal_type or self._default_meal_type()
        self._touch_profile_activity()
        self.active_food = food
        self.active_meal_type = resolved_meal
        self.active_notes = notes

        if self.mqtt is not None:
            self.mqtt.publish_active_food(food.summary(), meal_type=resolved_meal)

        pushed = False
        if self.scale is not None and self.scale.connected:
            try:
                await self._push_food_to_scale(food)
                pushed = True
                _LOGGER.info(
                    "Pushed %r (%s) to scale for %s",
                    food.name,
                    food.source,
                    resolved_meal,
                )
            except CosoriScaleError as err:
                _LOGGER.warning(
                    "Could not push %r to scale (%s); queued for when scale is ready",
                    food.name,
                    err,
                )
        else:
            _LOGGER.info(
                "Queued %r (%s) for %s; will push when scale connects",
                food.name,
                food.source,
                resolved_meal,
            )

        result = {
            "status": "ok",
            "pushed_to_scale": pushed,
            "meal_type": resolved_meal,
            "food": food.summary(),
        }
        self.last_event = result
        return result

    async def handle_barcode(
        self,
        barcode: str,
        meal_type: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Look up a barcode via SparkyFitness and push its macros to the scale."""
        clean_barcode = (barcode or "").strip().strip('"').strip("'").strip()
        if not clean_barcode:
            raise ValueError("Barcode cannot be empty")

        matched_profile = match_profile_barcode(clean_barcode, self._profiles)
        if matched_profile is not None:
            return await self.select_profile(matched_profile.id)

        self._touch_profile_activity()
        food = await self._active_sparky().lookup_barcode(clean_barcode)
        if food is None:
            result = {"status": "not_found", "barcode": clean_barcode}
            self.last_event = result
            _LOGGER.warning("Barcode %s not found in SparkyFitness", clean_barcode)
            return result

        return await self._activate_food(food, meal_type=meal_type, notes=notes)

    async def select_food(
        self,
        food_id: str,
        *,
        meal_type: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Select a non-barcode food by SparkyFitness ID and push it to the scale."""
        clean_id = (food_id or "").strip()
        if not clean_id:
            raise ValueError("food_id cannot be empty")

        self._touch_profile_activity()
        food = await self._active_sparky().get_food_by_id(clean_id)
        if food is None:
            result = {"status": "not_found", "food_id": clean_id}
            self.last_event = result
            _LOGGER.warning("Food ID %s not found in SparkyFitness", clean_id)
            return result

        return await self._activate_food(food, meal_type=meal_type, notes=notes)

    async def search_foods(self, query: str, *, limit: int = 15) -> list[dict[str, Any]]:
        """Search SparkyFitness foods and return compact summaries."""
        clean = (query or "").strip()
        if not clean:
            raise ValueError("Search query cannot be empty")
        foods = await self._active_sparky().search_foods(clean, limit=limit)
        return [f.summary() for f in foods]

    async def get_quick_foods(self, *, limit: int = 10) -> dict[str, list[dict[str, Any]]]:
        """Return recent and top foods from SparkyFitness as compact summaries."""
        data = await self._active_sparky().get_recent_and_top_foods(limit=limit)
        return {
            "recent": [f.summary() for f in data.get("recent", [])],
            "top": [f.summary() for f in data.get("top", [])],
        }

    def _active_presets_list(self) -> list[ScalePreset]:
        live = list(getattr(self.scale, "presets", None) or []) if self.scale is not None else []
        if live:
            return live
        return list(self._cached_presets)

    def get_scale_presets(self) -> list[dict[str, Any]]:
        """Return compact summaries of the scale presets (cached while asleep)."""
        return [p.summary() for p in self._active_presets_list()]

    def _require_connected_scale(self) -> Any:
        if self.scale is None or not self.scale.connected:
            raise CosoriNotConnectedError("Cosori scale is not connected")
        return self.scale

    async def refresh_presets(self) -> dict[str, Any]:
        """Re-query presets from the connected scale via `0x4443`."""
        scale = self._require_connected_scale()
        loaded = list(await scale.query_presets())
        self._cached_presets = loaded
        return {
            "status": "ok",
            "count": len(loaded),
            "presets": [p.summary() for p in loaded],
        }

    async def edit_preset(
        self,
        slot_id: int,
        *,
        name: str,
        calories_100g: float,
        carbs_100g: float,
        protein_100g: float,
        fat_100g: float,
        salt_100g: float,
        sodium_mg_100g: float | None = None,
    ) -> dict[str, Any]:
        """Update a preset slot's name and per-100g macros via `0x4440`."""
        scale = self._require_connected_scale()
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Preset name cannot be empty")
        existing = self._active_presets_list()
        idx = next((i for i, p in enumerate(existing) if p.slot_id == slot_id), None)
        if idx is None:
            return {"status": "not_found", "slot_id": slot_id}

        old_nut = existing[idx].nutrition
        ref = existing[idx].reference_weight_g if existing[idx].reference_weight_g > 0 else 100.0
        scale_factor = 100.0 / ref
        sodium_mg = (
            float(sodium_mg_100g)
            if sodium_mg_100g is not None
            else float(salt_100g) * 400.0
        )
        updated_nut = NutritionValues(
            calories_kcal=max(0.0, float(calories_100g)),
            protein_g=max(0.0, float(protein_100g)),
            total_fat_g=max(0.0, float(fat_100g)),
            saturated_fat_g=round(old_nut.saturated_fat_g * scale_factor, 1),
            trans_fat_g=round(old_nut.trans_fat_g * scale_factor, 1),
            total_carbs_g=max(0.0, float(carbs_100g)),
            dietary_fiber_g=round(old_nut.dietary_fiber_g * scale_factor, 1),
            sugars_g=round(old_nut.sugars_g * scale_factor, 1),
            cholesterol_mg=round(old_nut.cholesterol_mg * scale_factor, 1),
            sodium_mg=max(0.0, sodium_mg),
            iron_mg=round(old_nut.iron_mg * scale_factor, 1),
        )
        existing[idx] = ScalePreset(
            slot_id=slot_id,
            name=clean_name,
            reference_weight_g=100.0,
            nutrition=updated_nut,
        )
        saved = list(await scale.set_presets(existing))
        self._cached_presets = saved
        result = {
            "status": "ok",
            "count": len(saved),
            "presets": [p.summary() for p in saved],
        }
        self.last_event = result
        return result

    async def move_preset(self, slot_id: int, direction: str) -> dict[str, Any]:
        """Swap a preset slot up or down and rewrite slots via `0x4440`."""
        scale = self._require_connected_scale()
        if direction not in ("up", "down"):
            raise ValueError("direction must be 'up' or 'down'")
        existing = self._active_presets_list()
        idx = next((i for i, p in enumerate(existing) if p.slot_id == slot_id), None)
        if idx is None:
            return {"status": "not_found", "slot_id": slot_id}

        target_idx = idx - 1 if direction == "up" else idx + 1
        if 0 <= target_idx < len(existing):
            existing[idx], existing[target_idx] = existing[target_idx], existing[idx]

        saved = list(await scale.set_presets(existing))
        self._cached_presets = saved
        result = {
            "status": "ok",
            "count": len(saved),
            "presets": [p.summary() for p in saved],
        }
        self.last_event = result
        return result

    async def sync_top_presets(self, *, limit: int = 6) -> dict[str, Any]:
        """Push top (topped up with recent) SparkyFitness foods to scale preset slots."""
        scale = self._require_connected_scale()
        data = await self._active_sparky().get_recent_and_top_foods(limit=limit)
        picked: list[SparkyFood] = []
        seen: set[str] = set()
        for food in [*(data.get("top") or []), *(data.get("recent") or [])]:
            key = food.food_id or food.name.strip().lower()
            if key in seen:
                continue
            seen.add(key)
            picked.append(food)
            if len(picked) >= limit:
                break

        presets = [_sparky_food_to_preset(i, food) for i, food in enumerate(picked, start=1)]
        saved = list(await scale.set_presets(presets))
        self._cached_presets = saved
        result = {
            "status": "ok",
            "count": len(saved),
            "presets": [p.summary() for p in saved],
        }
        self.last_event = result
        return result

    async def add_food_to_presets(
        self,
        food_id: str,
        *,
        max_slots: int = 10,
    ) -> dict[str, Any]:
        """Pin a SparkyFitness food to the scale's preset slots via `0x4440`."""
        scale = self._require_connected_scale()
        clean_id = (food_id or "").strip()
        if not clean_id:
            raise ValueError("food_id cannot be empty")
        self._touch_profile_activity()
        food = await self._active_sparky().get_food_by_id(clean_id)
        if food is None:
            return {"status": "not_found", "food_id": clean_id}

        existing = self._active_presets_list()
        target_name = food.name.strip().lower()
        new_preset = _sparky_food_to_preset(len(existing) + 1, food)
        updated: list[ScalePreset] = []
        replaced = False
        for item in existing:
            if item.name.strip().lower() == target_name:
                updated.append(
                    ScalePreset(
                        slot_id=item.slot_id,
                        name=new_preset.name,
                        reference_weight_g=new_preset.reference_weight_g,
                        nutrition=new_preset.nutrition,
                    )
                )
                replaced = True
            else:
                updated.append(item)
        if not replaced:
            updated.append(new_preset)
            if len(updated) > max_slots:
                updated = updated[-max_slots:]

        saved = list(await scale.set_presets(updated))
        self._cached_presets = saved
        result = {
            "status": "ok",
            "count": len(saved),
            "presets": [p.summary() for p in saved],
        }
        self.last_event = result
        return result

    async def remove_preset(self, slot_id: int) -> dict[str, Any]:
        """Remove a preset slot from the scale and rewrite remaining slots via `0x4440`."""
        scale = self._require_connected_scale()
        existing = self._active_presets_list()
        remaining = [p for p in existing if p.slot_id != slot_id]
        if len(remaining) == len(existing):
            return {"status": "not_found", "slot_id": slot_id}

        saved = list(await scale.set_presets(remaining))
        self._cached_presets = saved
        result = {
            "status": "ok",
            "count": len(saved),
            "presets": [p.summary() for p in saved],
        }
        self.last_event = result
        return result

    async def select_preset(
        self,
        slot_id: int,
        *,
        meal_type: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Select a built-in/saved scale preset by slot_id and push it to the scale."""
        presets = self._active_presets_list()
        match = next((p for p in presets if p.slot_id == slot_id), None)
        if match is None:
            result = {"status": "not_found", "slot_id": slot_id}
            self.last_event = result
            return result
        food = SparkyFood.from_scale_preset(match.slot_id, match.name, match.to_per_100g())
        return await self._activate_food(food, meal_type=meal_type, notes=notes)

    def _handle_preset_select(self, preset: ScalePreset) -> None:
        """Activate a preset selected physically on the scale without clobbering its screen."""
        food = SparkyFood.from_scale_preset(preset.slot_id, preset.name, preset.to_per_100g())
        resolved_meal = (
            infer_meal_type()
            if self.config.default_meal_type.lower() == "auto"
            else self.config.default_meal_type
        )
        self.active_food = food
        self.active_meal_type = resolved_meal
        self.active_notes = None
        if self.mqtt is not None:
            self.mqtt.publish_active_food(food.summary(), meal_type=resolved_meal)
        self.last_event = {
            "status": "ok",
            "pushed_to_scale": False,
            "source": "scale_preset",
            "meal_type": resolved_meal,
            "food": food.summary(),
        }
        _LOGGER.info(
            "Activated physical scale preset [%d] %r for %s",
            preset.slot_id,
            preset.name,
            resolved_meal,
        )

    # ------------------------------------------------------------------
    # Persistent State & Offline History (0x4446)
    # ------------------------------------------------------------------
    def _load_state(self) -> None:
        try:
            if not self._state_path.exists():
                return
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            epoch = data.get("last_offline_sync_epoch")
            if isinstance(epoch, int):
                self._last_offline_sync_epoch = epoch
            keys = data.get("handled_keys")
            if isinstance(keys, list):
                self._handled_history_keys = [str(k) for k in keys][-500:]
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not load state file %s: %s", self._state_path, err)

    def _save_state(self) -> None:
        payload = {
            "last_offline_sync_epoch": self._last_offline_sync_epoch,
            "handled_keys": self._handled_history_keys[-500:],
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as err:
            _LOGGER.warning("Could not save state file %s: %s", self._state_path, err)

    def _mark_history_handled(self, key: str, *, timestamp: int | None = None) -> None:
        if key not in self._handled_history_keys:
            self._handled_history_keys.append(key)
            if len(self._handled_history_keys) > 500:
                self._handled_history_keys = self._handled_history_keys[-500:]
        if timestamp is not None:
            self._last_offline_sync_epoch = max(
                self._last_offline_sync_epoch or 0,
                int(timestamp),
            )
        self._save_state()

    def _current_offline_history_objects(self) -> list[OfflineHistoryRecord]:
        live = getattr(self.scale, "offline_history", None) if self.scale else None
        if live:
            self._cached_offline_history = list(live)
        return list(self._cached_offline_history)

    def get_offline_history(self, *, include_synced: bool = False) -> list[dict[str, Any]]:
        """Return cached/live offline weighing records, newest first."""
        handled = set(self._handled_history_keys)
        records = sorted(
            self._current_offline_history_objects(),
            key=lambda r: (r.timestamp, r.record_id),
            reverse=True,
        )
        out: list[dict[str, Any]] = []
        for rec in records:
            is_synced = rec.record_key in handled
            if is_synced and not include_synced:
                continue
            item = rec.summary()
            item["synced"] = is_synced
            out.append(item)
        return out

    async def refresh_offline_history(self) -> dict[str, Any]:
        """Re-query 0x4446 offline history from the scale and auto-sync new records."""
        if self.scale is None or not self.scale.connected:
            raise CosoriNotConnectedError("The scale is not connected")
        records = await self.scale.query_offline_history(since_epoch=0)
        self._cached_offline_history = list(records)
        auto_synced = await self._auto_sync_offline_history()
        unsynced = self.get_offline_history(include_synced=False)
        return {
            "status": "ok",
            "records": unsynced,
            "unsynced_count": len(unsynced),
            "auto_synced": auto_synced,
        }

    async def _match_sparky_food_by_name(self, name: str) -> SparkyFood | None:
        try:
            candidates = await self._active_sparky().search_foods(name, limit=10)
            target = name.strip().lower()
            return next(
                (c for c in candidates if c.food_id and c.name.strip().lower() == target),
                None,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Name match search for %r failed (%s); logging directly", name, err)
            return None

    async def log_offline_record(
        self,
        record_key: str,
        *,
        meal_type: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Log a specific offline history record to SparkyFitness with its original timestamp."""
        records = self._current_offline_history_objects()
        match = next((r for r in records if r.record_key == record_key), None)
        if match is None:
            return {"status": "not_found", "record_key": record_key}

        local_dt = match.logged_at.astimezone()
        entry_date = local_dt.strftime("%Y-%m-%d")
        entry_time = local_dt.strftime("%H:%M")
        resolved_meal = meal_type or (
            infer_meal_type(local_dt)
            if self.config.default_meal_type.lower() == "auto"
            else self.config.default_meal_type
        )
        resolved_note = (
            notes
            if notes is not None
            else (f"{self.config.entry_note} (offline)" if self.config.entry_note else None)
        )
        fallback = SparkyFood.from_scale_preset(
            match.record_id,
            match.name,
            match.to_per_100g(),
        )

        if self.config.dry_run:
            payload = self._active_sparky().build_entry_payload(
                fallback,
                match.weight_g,
                resolved_meal,
                entry_date=entry_date,
                entry_time=entry_time,
                notes=resolved_note,
            )
            result = {
                "status": "dry_run",
                "record_key": record_key,
                "weight_g": round(match.weight_g, 1),
                "meal_type": resolved_meal,
                "food": match.name,
                "entry_date": entry_date,
                "entry_time": entry_time,
                "would_post": payload,
            }
            self.last_event = result
            _LOGGER.info(
                "[DRY RUN] Would sync offline %.1fg of %r (%s %s) to %s",
                match.weight_g,
                match.name,
                entry_date,
                entry_time,
                resolved_meal,
            )
            return result

        exact = await self._match_sparky_food_by_name(match.name)
        food_to_log = exact or fallback
        if exact is not None:
            _LOGGER.info(
                "Matched offline record %r to existing SparkyFitness food %s",
                match.name,
                exact.food_id,
            )
        entry = await self._active_sparky().log_entry(
            food_to_log,
            match.weight_g,
            resolved_meal,
            entry_date=entry_date,
            entry_time=entry_time,
            notes=resolved_note,
        )
        self._mark_history_handled(match.record_key, timestamp=match.timestamp)
        result = {
            "status": "logged",
            "record_key": record_key,
            "weight_g": round(match.weight_g, 1),
            "meal_type": resolved_meal,
            "food": match.name,
            "entry_date": entry_date,
            "entry_time": entry_time,
            "entry": entry,
        }
        self.last_event = result
        if self.mqtt is not None:
            self.mqtt.publish_last_logged(result)
        _LOGGER.info(
            "Synced offline %.1fg of %r (%s %s) to %s",
            match.weight_g,
            match.name,
            entry_date,
            entry_time,
            resolved_meal,
        )
        return result

    def dismiss_offline_record(self, record_key: str) -> dict[str, Any]:
        """Mark an offline history record as dismissed without logging it."""
        records = self._current_offline_history_objects()
        match = next((r for r in records if r.record_key == record_key), None)
        if match is None:
            return {"status": "not_found", "record_key": record_key}
        self._mark_history_handled(match.record_key, timestamp=match.timestamp)
        return {
            "status": "dismissed",
            "record_key": record_key,
            "records": self.get_offline_history(),
        }

    async def sync_all_offline_history(self) -> dict[str, Any]:
        """Log all currently unsynced offline records in chronological order."""
        handled = set(self._handled_history_keys)
        pending = sorted(
            (r for r in self._current_offline_history_objects() if r.record_key not in handled),
            key=lambda r: (r.timestamp, r.record_id),
        )
        results: list[dict[str, Any]] = []
        for rec in pending:
            results.append(await self.log_offline_record(rec.record_key))
        return {
            "status": "ok",
            "dry_run": self.config.dry_run,
            "synced_count": sum(1 for r in results if r.get("status") == "logged"),
            "results": results,
            "records": self.get_offline_history(),
        }

    async def _auto_sync_offline_history(self) -> list[dict[str, Any]]:
        """Auto-sync new offline records strictly newer than the last checkpoint.

        On first run (no checkpoint yet), records the current time as the
        baseline so pre-existing historical scale entries stay visible in the
        History tab for manual review instead of spamming SparkyFitness.
        """
        if self._last_offline_sync_epoch is None:
            self._last_offline_sync_epoch = int(time.time())
            self._save_state()
            return []
        if not self.config.auto_sync_offline_history:
            return []

        handled = set(self._handled_history_keys)
        new_records = sorted(
            (
                r
                for r in self._current_offline_history_objects()
                if r.timestamp > self._last_offline_sync_epoch
                and r.record_key not in handled
                and r.weight_g >= self.config.min_weight_g
            ),
            key=lambda r: (r.timestamp, r.record_id),
        )
        results: list[dict[str, Any]] = []
        for rec in new_records:
            try:
                results.append(await self.log_offline_record(rec.record_key))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Auto-sync failed for offline record %s (%r): %s",
                    rec.record_key,
                    rec.name,
                    err,
                )
        return results

    async def handle_tick_confirm(self, final_weight_g: float) -> dict[str, Any]:
        """Handle physical tick confirmation from the scale with guardrails."""
        food = self.active_food
        meal_type = self.active_meal_type or infer_meal_type()

        now_mono = time.monotonic()
        if (
            self._last_confirmed_tick_monotonic is not None
            and (now_mono - self._last_confirmed_tick_monotonic) < self.config.tick_debounce_seconds
        ):
            result = {
                "status": "ignored",
                "reason": "debounced",
                "weight_g": final_weight_g,
            }
            self.last_event = result
            _LOGGER.info("Ignoring debounced tick at %.1fg", final_weight_g)
            return result

        if food is None:
            result = {
                "status": "ignored",
                "reason": "no_active_food",
                "weight_g": final_weight_g,
            }
            self.last_event = result
            _LOGGER.info("Ignoring tick at %.1fg: no active food selected", final_weight_g)
            return result

        if final_weight_g < self.config.min_weight_g:
            result = {
                "status": "rejected",
                "reason": "weight_too_low",
                "weight_g": final_weight_g,
                "min_weight_g": self.config.min_weight_g,
            }
            self.last_event = result
            _LOGGER.warning(
                "Rejecting tick for %r: weight %.1fg below minimum %.1fg",
                food.name,
                final_weight_g,
                self.config.min_weight_g,
            )
            return result

        last_updated = getattr(self.scale, "last_updated", None) if self.scale else None
        if isinstance(last_updated, dt.datetime):
            now = dt.datetime.now(dt.timezone.utc)
            if last_updated.tzinfo is None:
                last_updated = last_updated.replace(tzinfo=dt.timezone.utc)
            age_seconds = (now - last_updated).total_seconds()
            if age_seconds > self.config.stale_reading_seconds:
                result = {
                    "status": "rejected",
                    "reason": "stale_reading",
                    "weight_g": final_weight_g,
                    "age_seconds": round(age_seconds, 2),
                }
                self.last_event = result
                _LOGGER.warning(
                    "Rejecting tick for %r: stale reading (%.1fs old)",
                    food.name,
                    age_seconds,
                )
                return result

        resolved_note = (
            self.active_notes
            if self.active_notes is not None
            else self._default_entry_note()
        )
        self._touch_profile_activity()

        if self.config.dry_run:
            payload = self._active_sparky().build_entry_payload(
                food,
                final_weight_g,
                meal_type,
                notes=resolved_note,
            )
            self._last_confirmed_tick_monotonic = time.monotonic()
            self.active_food = None
            self.active_meal_type = None
            self.active_notes = None
            result = {
                "status": "dry_run",
                "weight_g": final_weight_g,
                "meal_type": meal_type,
                "food": food.name,
                "would_post": payload,
            }
            self.last_event = result
            if self.mqtt is not None:
                self.mqtt.publish_last_logged(result)
                self.mqtt.publish_active_food(None)
            _LOGGER.info(
                "[DRY RUN] Would log %.1fg of %r to %s: %s",
                final_weight_g,
                food.name,
                meal_type,
                payload,
            )
            return result

        try:
            food_to_log = food
            if food.source == "scale_preset" and food.food_id is None:
                exact = await self._match_sparky_food_by_name(food.name)
                if exact is not None:
                    _LOGGER.info(
                        "Matched scale preset %r to existing SparkyFitness food %s",
                        food.name,
                        exact.food_id,
                    )
                    food_to_log = exact

            entry = await self._active_sparky().log_entry(
                food_to_log,
                final_weight_g,
                meal_type,
                notes=resolved_note,
            )
        except Exception as err:  # noqa: BLE001
            result = {
                "status": "error",
                "reason": str(err),
                "weight_g": final_weight_g,
                "food": food.name,
            }
            self.last_event = result
            _LOGGER.error("Failed to log %r (%.1fg): %s", food.name, final_weight_g, err)
            return result

        self._last_confirmed_tick_monotonic = time.monotonic()
        self.active_food = None
        self.active_meal_type = None
        self.active_notes = None
        result = {
            "status": "logged",
            "weight_g": final_weight_g,
            "meal_type": meal_type,
            "food": food.name,
            "entry": entry,
        }
        self.last_event = result
        if self.mqtt is not None:
            self.mqtt.publish_last_logged(result)
            self.mqtt.publish_active_food(None)
        _LOGGER.info("Logged %.1fg of %r to %s", final_weight_g, food.name, meal_type)
        return result

    async def clear_active_food(self) -> None:
        """Clear the queued/active food and reset the scale display mode."""
        self.active_food = None
        self.active_meal_type = None
        self.active_notes = None
        if self.mqtt is not None:
            self.mqtt.publish_active_food(None)
        if self.scale is not None and self.scale.connected:
            await self.scale.clear_nutrition_profile()

    def get_status(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of service and scale state."""
        scale = self.scale
        last_updated = getattr(scale, "last_updated", None) if scale else None
        scale_info = {
            "connected": bool(scale and scale.connected),
            "latest_weight_g": getattr(scale, "latest_weight_g", None) if scale else None,
            "is_stable": bool(getattr(scale, "is_stable", False)) if scale else False,
            "latest_unit": getattr(scale, "latest_unit", None) if scale else None,
            "last_updated": last_updated.isoformat() if isinstance(last_updated, dt.datetime) else None,
            "battery_percent": getattr(scale, "battery_percent", None) if scale else None,
            "rssi": getattr(scale, "rssi", None) if scale else None,
            "standby_seconds": getattr(scale, "standby_seconds", None) if scale else None,
            "presets": self.get_scale_presets(),
            "offline_history": self.get_offline_history(),
        }
        active_prof = self.active_profile()
        active_scaled: dict[str, float] | None = None
        if self.active_food is not None:
            weight_g = max(0.0, float(scale_info["latest_weight_g"] or 0.0))
            per100 = self.active_food.to_per_100g()
            factor = weight_g / 100.0
            active_scaled = {
                "weight_g": round(weight_g, 1),
                "calories_kcal": round(per100["calories_100g"] * factor, 1),
                "carbs_g": round(per100["carbs_100g"] * factor, 1),
                "protein_g": round(per100["protein_100g"] * factor, 1),
                "fat_g": round(per100["fat_100g"] * factor, 1),
                "salt_g": round(per100["salt_100g"] * factor, 2),
            }

        return {
            "dry_run": self.config.dry_run,
            "scale": scale_info,
            "mqtt": {
                "enabled": bool(self.mqtt and self.mqtt.config.enabled),
                "connected": bool(self.mqtt and self.mqtt.connected),
            },
            "scanner": {
                "enabled": bool(self.scanner and self.scanner.config.enabled),
                "connected": bool(self.scanner and self.scanner.connected),
                "device": getattr(self.scanner, "device_path", None) if self.scanner else None,
            },
            "active_food": self.active_food.summary() if self.active_food else None,
            "active_scaled": active_scaled,
            "active_meal_type": self.active_meal_type,
            "profiles": [p.summary() for p in self._profiles],
            "active_profile": active_prof.summary() if active_prof else None,
            "profile_auto_revert_minutes": self.config.profile_auto_revert_minutes,
            "last_event": self.last_event,
        }

    # ------------------------------------------------------------------
    # Background Loops
    # ------------------------------------------------------------------
    def _handle_weight(self, meas: Measurement) -> None:
        if self.mqtt is not None:
            self.mqtt.publish_weight(meas.weight_g, meas.unit, meas.stable)

    async def _push_food_to_scale(self, food: SparkyFood) -> None:
        macros = food.to_per_100g()
        await self.scale.send_nutrition_profile(name=food.name, **macros)

    def _make_disconnect_handler(self, scale: Any) -> Any:
        def _handler() -> None:
            self._on_scale_disconnect(scale)

        return _handler

    def _on_scale_disconnect(self, scale: Any | None = None) -> None:
        if scale is not None and scale is not self.scale:
            _LOGGER.debug("Ignoring disconnect callback from replaced scale client")
            return
        _LOGGER.info("Cosori scale disconnected; waiting to reconnect")
        if self.mqtt is not None:
            self.mqtt.publish_scale_connected(False)
        self._disconnect_event.set()

    async def _safe_disconnect_scale(self, scale: Any | None) -> None:
        if scale is None:
            return
        try:
            await scale.disconnect()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Error disconnecting scale client", exc_info=True)

    async def _scale_connection_loop(self) -> None:
        while self._running:
            new_scale: Any | None = None
            try:
                if self.scale is None or not self.scale.connected:
                    _LOGGER.debug("Waiting for Cosori scale advertisement...")
                    device = await CosoriScaleClient.discover(
                        timeout=15.0,
                        address=self.config.cosori_address,
                    )
                    if device is None:
                        continue
                    new_scale = CosoriScaleClient(
                        device,
                        mac_address=self.config.cosori_mac,
                        on_weight=self._handle_weight,
                        on_preset_select=self._handle_preset_select,
                        on_tick_confirm=self.handle_tick_confirm,
                    )
                    new_scale._on_disconnect = self._make_disconnect_handler(new_scale)
                    self.scale = new_scale
                    self._disconnect_event.clear()
                    await new_scale.connect(timeout=10.0)
                    if not new_scale.connected:
                        raise ConnectionError("Scale disconnected during initialization")
                    if getattr(new_scale, "presets", None):
                        self._cached_presets = list(new_scale.presets)
                    if getattr(new_scale, "offline_history", None) is not None:
                        self._cached_offline_history = list(new_scale.offline_history)
                    if self.config.scale_standby_seconds is not None:
                        try:
                            await new_scale.set_standby_seconds(self.config.scale_standby_seconds)
                        except CosoriScaleError as err:
                            _LOGGER.warning("Could not apply standby timeout: %s", err)
                    await self._auto_sync_offline_history()
                    scale_rssi = getattr(new_scale, "rssi", None)
                    if isinstance(scale_rssi, int):
                        _LOGGER.info("Connected to Cosori scale (RSSI: %d dBm)", scale_rssi)
                        if scale_rssi <= -82:
                            _LOGGER.warning(
                                "Weak BLE signal (%d dBm); move Bluetooth adapter closer or use a USB 2.0 extension cable to avoid drops",
                                scale_rssi,
                            )
                    else:
                        _LOGGER.info("Connected to Cosori scale")
                    if self.mqtt is not None:
                        self.mqtt.publish_scale_connected(True)
                        if new_scale.battery_percent is not None:
                            self.mqtt.publish_battery(new_scale.battery_percent)
                        if isinstance(scale_rssi, int):
                            self.mqtt.publish_rssi(scale_rssi)
                        active_prof = self.active_profile()
                        if active_prof is not None:
                            self.mqtt.publish_active_profile(active_prof.name)
                    if self.active_food is not None:
                        await self._push_food_to_scale(self.active_food)

                while self._running and self.scale is not None and self.scale.connected:
                    await self._disconnect_event.wait()
                    self._disconnect_event.clear()
                # Disconnect and clear scale so we wait passively for its wake
                # advertisement instead of orphaning a BlueZ connection or
                # hammering connect() while the scale is asleep.
                old_scale = self.scale
                self.scale = None
                await self._safe_disconnect_scale(old_scale)
            except asyncio.CancelledError:
                break
            except Exception as err:  # noqa: BLE001
                detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                _LOGGER.warning(
                    "Scale reconnect failed (%s); retrying in %.1fs",
                    detail,
                    self.config.reconnect_delay_seconds,
                )
                old_scale = self.scale or new_scale
                self.scale = None
                await self._safe_disconnect_scale(old_scale)
                await asyncio.sleep(self.config.reconnect_delay_seconds)

    async def _handle_scanner_barcode(self, barcode: str) -> None:
        try:
            result = await self.handle_barcode(barcode)
            _LOGGER.info("evdev scan %s -> %s", barcode, result.get("status"))
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("evdev scan %s failed: %s", barcode, err)

    async def _stdin_loop(self) -> None:
        _LOGGER.info("stdin barcode listener active (type/scan a barcode + Enter)")
        while self._running:
            try:
                line = await asyncio.to_thread(sys.stdin.readline)
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                break

            if line == "":
                # EOF (e.g. running detached without a TTY)
                break

            barcode = line.strip()
            if not barcode:
                continue

            try:
                result = await self.handle_barcode(barcode)
                _LOGGER.info("stdin scan %s -> %s", barcode, result.get("status"))
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("stdin scan %s failed: %s", barcode, err)


class ScanRequest(BaseModel):
    barcode: str = Field(..., description="Barcode (EAN/UPC/store label) to look up.")
    meal_type: str | None = Field(
        default=None,
        description="Optional meal type name (e.g. 'Lunch') or UUID.",
    )
    notes: str | None = Field(
        default=None,
        description="Optional markdown note attached to the logged SparkyFitness entry.",
    )


class SelectFoodRequest(BaseModel):
    food_id: str = Field(..., description="SparkyFitness food UUID to load onto the scale.")
    meal_type: str | None = Field(
        default=None,
        description="Optional meal type name (e.g. 'Lunch') or UUID.",
    )
    notes: str | None = Field(
        default=None,
        description="Optional markdown note attached to the logged SparkyFitness entry.",
    )


class PresetSelectRequest(BaseModel):
    meal_type: str | None = Field(
        default=None,
        description="Optional meal type name (e.g. 'Lunch') or UUID.",
    )
    notes: str | None = Field(
        default=None,
        description="Optional markdown note attached to the logged SparkyFitness entry.",
    )


class PresetSyncRequest(BaseModel):
    limit: int = Field(default=6, ge=1, le=12, description="Number of top/recent foods to sync.")


class PresetAddRequest(BaseModel):
    food_id: str = Field(..., description="SparkyFitness food UUID to pin to the scale.")


class PresetEditRequest(BaseModel):
    name: str = Field(..., min_length=1, description="Preset display name (truncated to 20 bytes).")
    calories_100g: float = Field(..., ge=0.0)
    carbs_100g: float = Field(..., ge=0.0)
    protein_100g: float = Field(..., ge=0.0)
    fat_100g: float = Field(..., ge=0.0)
    salt_100g: float = Field(default=0.0, ge=0.0)
    sodium_mg_100g: float | None = Field(default=None, ge=0.0)


class PresetMoveRequest(BaseModel):
    direction: Literal["up", "down"]


class LoginRequest(BaseModel):
    password: str = Field(..., description="Configured WEB_PASSWORD.")


class ProfileSelectRequest(BaseModel):
    profile: str = Field(..., min_length=1, description="Profile ID, name, or barcode code.")


class ScaleStandbyRequest(BaseModel):
    seconds: int = Field(..., ge=30, le=1800, description="Auto-sleep timeout in seconds.")


class ScaleUnitRequest(BaseModel):
    unit: str = Field(..., min_length=1, description="Display unit (e.g. 'g', 'oz', 'mL water').")


class ScaleUnitConfigRequest(BaseModel):
    mask: int | None = Field(default=None, ge=1, le=ALL_UNITS_MASK)
    units: list[str] | None = Field(default=None)


UI_HTML_PATH = Path(__file__).resolve().parent / "ui.html"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    orchestrator: BridgeOrchestrator | None = None,
    *,
    auth: AuthManager | None = None,
) -> FastAPI:
    """Create the FastAPI app wired to the given (or env-configured) orchestrator."""
    owns_lifecycle = orchestrator is None

    if orchestrator is None:
        config = BridgeConfig.from_env()
        sparky = SparkyClient(
            base_url=config.sparky_url,
            token=config.sparky_token,
            verify_ssl=config.sparky_verify_ssl,
            barcode_provider_id=config.sparky_barcode_provider_id,
        )
        mqtt_cfg = MqttConfig.from_env()
        mqtt = MqttBridge(mqtt_cfg) if mqtt_cfg.enabled else None
        scanner_cfg = ScannerConfig.from_env()
        scanner = EvdevScanner(scanner_cfg) if scanner_cfg.enabled else None
        profiles = load_profiles(
            default_token=config.sparky_token,
            default_url=config.sparky_url,
        )
        orchestrator = BridgeOrchestrator(
            sparky,
            config,
            mqtt=mqtt,
            scanner=scanner,
            profiles=profiles,
        )
        if auth is None:
            auth = AuthManager(AuthConfig.from_env())
    elif auth is None:
        auth = AuthManager(AuthConfig())

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if owns_lifecycle:
            await orchestrator.start()
        try:
            yield
        finally:
            if owns_lifecycle:
                await orchestrator.stop()

    app = FastAPI(title="Cosori SmartSync Bridge", version="0.3.2", lifespan=lifespan)
    app.state.orchestrator = orchestrator
    app.state.auth = auth

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next: Any) -> Response:
        if not auth.enabled:
            request.state.auth_bypassed = False
            return await call_next(request)

        client_ip = request.client.host if request.client else None
        if await auth.is_bypassed(client_ip, request.headers):
            request.state.auth_bypassed = True
            return await call_next(request)

        if auth.config.bypass_hosts_only:
            if request.method == "GET" and request.url.path == "/":
                return Response(status_code=403, headers={"Cache-Control": "no-store"})
            return JSONResponse(
                content={"detail": "Forbidden"},
                status_code=403,
            )

        if request.url.path in ("/auth/login", "/auth/logout"):
            request.state.auth_bypassed = False
            return await call_next(request)

        if auth.is_authenticated(request.headers, request.cookies):
            request.state.auth_bypassed = False
            return await call_next(request)

        if request.method == "GET" and request.url.path == "/":
            return HTMLResponse(
                content=LOGIN_HTML,
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )

        return JSONResponse(
            content={"detail": "Authentication required"},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="Cosori SmartSync"'},
        )

    @app.post("/auth/login")
    async def login(body: LoginRequest, response: Response) -> dict[str, str]:
        if not auth.password_enabled:
            return {"status": "ok"}
        if not auth.verify_password(body.password):
            raise HTTPException(status_code=401, detail="Invalid password")
        token = auth.create_session_token()
        response.set_cookie(
            key=auth.COOKIE_NAME,
            value=token,
            max_age=auth.config.cookie_max_age_seconds,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return {"status": "ok"}

    @app.post("/auth/logout")
    async def logout(response: Response) -> dict[str, str]:
        response.delete_cookie(key=auth.COOKIE_NAME, path="/")
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if not UI_HTML_PATH.exists():
            raise HTTPException(status_code=404, detail="ui.html not found")
        return HTMLResponse(
            content=UI_HTML_PATH.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/static/html5-qrcode.min.js")
    async def barcode_scanner_script() -> FileResponse:
        script_path = STATIC_DIR / "html5-qrcode.min.js"
        if not script_path.exists():
            raise HTTPException(status_code=404, detail="html5-qrcode.min.js not found")
        return FileResponse(
            path=script_path,
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    async def browser_icons() -> Response:
        return Response(status_code=204)

    @app.get("/status")
    async def get_status(request: Request) -> dict[str, Any]:
        status = orchestrator.get_status()
        status["auth"] = {
            "enabled": auth.enabled,
            "bypassed": bool(getattr(request.state, "auth_bypassed", False)),
            "bypass_hosts_only": auth.config.bypass_hosts_only,
        }
        return status

    @app.get("/foods/quick")
    async def quick_foods(limit: int = Query(default=10, ge=1, le=50)) -> dict[str, Any]:
        try:
            return await orchestrator.get_quick_foods(limit=limit)
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    @app.get("/presets")
    async def list_presets() -> dict[str, Any]:
        return {"presets": orchestrator.get_scale_presets()}

    @app.post("/presets/refresh")
    async def refresh_presets() -> dict[str, Any]:
        try:
            return await orchestrator.refresh_presets()
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    @app.post("/presets/sync")
    async def sync_presets(body: PresetSyncRequest | None = None) -> dict[str, Any]:
        try:
            return await orchestrator.sync_top_presets(limit=body.limit if body else 6)
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    @app.post("/presets/add")
    async def add_preset(body: PresetAddRequest) -> dict[str, Any]:
        try:
            result = await orchestrator.add_food_to_presets(body.food_id)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.post("/presets/{slot_id}")
    async def select_preset(
        slot_id: int,
        body: PresetSelectRequest | None = None,
    ) -> dict[str, Any]:
        result = await orchestrator.select_preset(
            slot_id,
            meal_type=body.meal_type if body else None,
            notes=body.notes if body else None,
        )
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.put("/presets/{slot_id}")
    async def edit_preset(slot_id: int, body: PresetEditRequest) -> dict[str, Any]:
        try:
            result = await orchestrator.edit_preset(
                slot_id,
                name=body.name,
                calories_100g=body.calories_100g,
                carbs_100g=body.carbs_100g,
                protein_100g=body.protein_100g,
                fat_100g=body.fat_100g,
                salt_100g=body.salt_100g,
                sodium_mg_100g=body.sodium_mg_100g,
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.post("/presets/{slot_id}/move")
    async def move_preset(slot_id: int, body: PresetMoveRequest) -> dict[str, Any]:
        try:
            result = await orchestrator.move_preset(slot_id, body.direction)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.delete("/presets/{slot_id}")
    async def delete_preset(slot_id: int) -> dict[str, Any]:
        try:
            result = await orchestrator.remove_preset(slot_id)
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.get("/history")
    async def list_offline_history(
        include_synced: bool = Query(default=False),
    ) -> dict[str, Any]:
        return {"records": orchestrator.get_offline_history(include_synced=include_synced)}

    @app.post("/history/refresh")
    async def refresh_offline_history() -> dict[str, Any]:
        try:
            return await orchestrator.refresh_offline_history()
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    @app.post("/history/sync")
    async def sync_offline_history() -> dict[str, Any]:
        try:
            return await orchestrator.sync_all_offline_history()
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    @app.post("/history/{record_key}/log")
    async def log_offline_history_record(
        record_key: str,
        body: PresetSelectRequest | None = None,
    ) -> dict[str, Any]:
        try:
            result = await orchestrator.log_offline_record(
                record_key,
                meal_type=body.meal_type if body else None,
                notes=body.notes if body else None,
            )
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.post("/history/{record_key}/dismiss")
    async def dismiss_offline_history_record(record_key: str) -> dict[str, Any]:
        result = orchestrator.dismiss_offline_record(record_key)
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.get("/foods/search")
    async def search_foods(
        q: str = Query(..., min_length=1),
        limit: int = Query(default=15, ge=1, le=50),
    ) -> dict[str, Any]:
        try:
            results = await orchestrator.search_foods(q, limit=limit)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        return {"query": q, "results": results}

    @app.post("/select")
    async def select_food(body: SelectFoodRequest) -> dict[str, Any]:
        try:
            result = await orchestrator.select_food(
                body.food_id,
                meal_type=body.meal_type,
                notes=body.notes,
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.post("/scan")
    async def scan_barcode(body: ScanRequest) -> dict[str, Any]:
        try:
            result = await orchestrator.handle_barcode(
                body.barcode,
                meal_type=body.meal_type,
                notes=body.notes,
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except SparkyError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.post("/clear")
    async def clear_food() -> dict[str, str]:
        await orchestrator.clear_active_food()
        return {"status": "cleared"}

    @app.get("/profiles")
    async def list_profiles() -> dict[str, Any]:
        active = orchestrator.active_profile()
        return {
            "profiles": [p.summary() for p in orchestrator.get_profiles()],
            "active_profile": active.summary() if active else None,
            "auto_revert_minutes": orchestrator.config.profile_auto_revert_minutes,
        }

    @app.post("/profiles/select")
    async def select_profile(body: ProfileSelectRequest) -> dict[str, Any]:
        try:
            result = await orchestrator.select_profile(body.profile)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        if result.get("status") == "not_found":
            raise HTTPException(status_code=404, detail=result)
        return result

    @app.get("/profiles/cards", response_class=HTMLResponse)
    async def profile_cards() -> HTMLResponse:
        html_page = render_profile_cards_html(orchestrator.get_profiles())
        return HTMLResponse(content=html_page, headers={"Cache-Control": "no-store"})

    @app.post("/scale/standby")
    async def set_scale_standby(body: ScaleStandbyRequest) -> dict[str, Any]:
        try:
            return await orchestrator.set_scale_standby(body.seconds)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    @app.post("/scale/unit")
    async def set_scale_unit(body: ScaleUnitRequest) -> dict[str, Any]:
        try:
            return await orchestrator.set_scale_unit(body.unit)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    @app.post("/scale/unit-config")
    async def set_scale_unit_config(body: ScaleUnitConfigRequest) -> dict[str, Any]:
        try:
            return await orchestrator.set_scale_unit_config(
                mask=body.mask,
                units=body.units,
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        except CosoriNotConnectedError as err:
            raise HTTPException(status_code=503, detail=str(err)) from err
        except CosoriScaleError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err

    return app


class _QuietStatusAccessFilter(logging.Filter):
    """Suppress noisy `GET /status` 200 polling entries from Uvicorn access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not ('"GET /status ' in msg and '" 200' in msg)


def main() -> None:
    """Configure logging and run the FastAPI bridge via Uvicorn."""
    import uvicorn

    cfg = BridgeConfig.from_env()
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=level_name,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if level_name != "DEBUG":
        logging.getLogger("uvicorn.access").addFilter(_QuietStatusAccessFilter())
    uvicorn.run(create_app(), host=cfg.host, port=cfg.port)


if __name__ == "__main__":
    main()
