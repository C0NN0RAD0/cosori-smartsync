"""Pure async HTTP client for the SparkyFitness REST API.

Zero BLE or FastAPI dependencies so it can be reused independently of the
transport layer or upstreamed cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
import logging
import os
from typing import Any
import uuid

import httpx

_LOGGER = logging.getLogger(__name__)

# Unit conversion factors to grams (treating 1 mL ≈ 1 g for scale display).
_UNIT_TO_GRAMS: dict[str, float] = {
    "g": 1.0,
    "gram": 1.0,
    "grams": 1.0,
    "ml": 1.0,
    "milliliter": 1.0,
    "milliliters": 1.0,
    "millilitre": 1.0,
    "millilitres": 1.0,
    "kg": 1000.0,
    "kilogram": 1000.0,
    "kilograms": 1000.0,
    "l": 1000.0,
    "liter": 1000.0,
    "liters": 1000.0,
    "litre": 1000.0,
    "litres": 1000.0,
    "oz": 28.349523125,
    "ounce": 28.349523125,
    "ounces": 28.349523125,
    "lb": 453.59237,
    "lbs": 453.59237,
    "pound": 453.59237,
    "pounds": 453.59237,
    "fl oz": 29.5735295625,
    "fl. oz": 29.5735295625,
    "floz": 29.5735295625,
    "fluid ounce": 29.5735295625,
    "fluid ounces": 29.5735295625,
}


class SparkyError(Exception):
    """Base error for SparkyFitness API operations."""


class SparkyAuthError(SparkyError):
    """Raised on HTTP 401/403 authentication or permission errors."""


class SparkyApiError(SparkyError):
    """Raised on unexpected non-2xx API responses."""

    def __init__(self, status_code: int, message: str, detail: Any = None) -> None:
        super().__init__(f"SparkyFitness HTTP {status_code}: {message}")
        self.status_code = status_code
        self.detail = detail


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_unit_grams(size: float, unit: str) -> float | None:
    norm = (unit or "").strip().lower()
    factor = _UNIT_TO_GRAMS.get(norm)
    if factor is None or size <= 0:
        return None
    return size * factor


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _normalize_api_base(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if not clean:
        raise ValueError("SPARKY_URL is required")
    if not clean.endswith("/api"):
        clean = f"{clean}/api"
    return clean


def _parse_bool_env(value: str | None, default: bool = True) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


@dataclass(frozen=True, slots=True)
class SparkyFood:
    """Normalized food item returned by SparkyFitness barcode/food endpoints."""

    source: str
    food_id: str | None
    variant_id: str | None
    name: str
    brand: str | None
    barcode: str | None
    serving_size: float
    serving_unit: str
    calories: float
    protein: float
    carbs: float
    fat: float
    saturated_fat: float = 0.0
    trans_fat: float = 0.0
    cholesterol: float = 0.0
    sodium: float = 0.0  # mg per serving
    dietary_fiber: float = 0.0
    sugars: float = 0.0
    iron: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api_response(
        cls,
        payload: dict[str, Any],
        *,
        barcode: str | None = None,
    ) -> SparkyFood | None:
        """Parse either a `/foods/barcode/{code}` envelope or a raw `Food` object."""
        if "food" in payload or "source" in payload:
            source = str(payload.get("source") or "unknown")
            food = payload.get("food")
            if source == "not_found" or not isinstance(food, dict):
                return None
        else:
            food = payload
            source = str(food.get("provider_type") or "local")

        variant = food.get("default_variant")
        if not isinstance(variant, dict):
            variants = food.get("variants")
            if isinstance(variants, list) and variants and isinstance(variants[0], dict):
                variant = variants[0]
            else:
                # Fall back to flat top-level nutrient fields if no variant object exists.
                variant = food

        # Support legacy OpenAPI FoodVariant shape where nutrients live under `data`.
        nutrients = variant.get("data") if isinstance(variant.get("data"), dict) else variant

        food_id = food.get("id")
        variant_id = variant.get("id") or food.get("default_variant_id")

        return cls(
            source=source,
            food_id=str(food_id) if food_id else None,
            variant_id=str(variant_id) if variant_id else None,
            name=str(food.get("name") or "Unknown Food"),
            brand=str(food["brand"]) if food.get("brand") else None,
            barcode=str(food.get("barcode") or barcode or "") or None,
            serving_size=_to_float(variant.get("serving_size"), 100.0),
            serving_unit=str(variant.get("serving_unit") or "g"),
            calories=_to_float(nutrients.get("calories")),
            protein=_to_float(nutrients.get("protein")),
            carbs=_to_float(nutrients.get("carbs")),
            fat=_to_float(nutrients.get("fat")),
            saturated_fat=_to_float(nutrients.get("saturated_fat")),
            trans_fat=_to_float(nutrients.get("trans_fat")),
            cholesterol=_to_float(nutrients.get("cholesterol")),
            sodium=_to_float(nutrients.get("sodium")),
            dietary_fiber=_to_float(nutrients.get("dietary_fiber")),
            sugars=_to_float(nutrients.get("sugars")),
            iron=_to_float(nutrients.get("iron")),
            raw=dict(food),
        )

    @classmethod
    def from_scale_preset(
        cls,
        slot_id: int,
        name: str,
        per_100g: dict[str, float],
    ) -> SparkyFood:
        """Build a SparkyFood representing a built-in/saved Cosori scale preset."""
        return cls(
            source="scale_preset",
            food_id=None,
            variant_id=None,
            name=name,
            brand=f"Scale Preset #{slot_id}",
            barcode=None,
            serving_size=100.0,
            serving_unit="g",
            calories=_to_float(per_100g.get("calories_100g")),
            protein=_to_float(per_100g.get("protein_100g")),
            carbs=_to_float(per_100g.get("carbs_100g")),
            fat=_to_float(per_100g.get("fat_100g")),
            saturated_fat=_to_float(per_100g.get("saturated_fat_100g")),
            trans_fat=_to_float(per_100g.get("trans_fat_100g")),
            cholesterol=_to_float(per_100g.get("cholesterol_mg_100g")),
            sodium=_to_float(per_100g.get("sodium_mg_100g")),
            dietary_fiber=_to_float(per_100g.get("fiber_100g")),
            sugars=_to_float(per_100g.get("sugars_100g")),
            iron=_to_float(per_100g.get("iron_mg_100g")),
            raw={"slot_id": slot_id, "name": name},
        )

    def serving_grams(self) -> float:
        """Convert this food's serving size/unit into grams (defaults to 100g)."""
        converted = _parse_unit_grams(self.serving_size, self.serving_unit)
        if converted is not None:
            return converted
        return self.serving_size if self.serving_size > 0 else 100.0

    def _select_scaling_source(self) -> tuple[float, dict[str, float]]:
        """Choose the best variant (preferring weight/volume) for per-100g scaling."""
        default_grams = _parse_unit_grams(self.serving_size, self.serving_unit)
        if default_grams is None:
            variants = self.raw.get("variants")
            if isinstance(variants, list):
                for variant in variants:
                    if not isinstance(variant, dict):
                        continue
                    v_size = _to_float(variant.get("serving_size"), 0.0)
                    v_unit = str(variant.get("serving_unit") or "")
                    v_grams = _parse_unit_grams(v_size, v_unit)
                    if v_grams is not None:
                        data = (
                            variant.get("data")
                            if isinstance(variant.get("data"), dict)
                            else variant
                        )
                        return v_grams, {
                            "calories": _to_float(data.get("calories")),
                            "protein": _to_float(data.get("protein")),
                            "carbs": _to_float(data.get("carbs")),
                            "fat": _to_float(data.get("fat")),
                            "saturated_fat": _to_float(data.get("saturated_fat")),
                            "trans_fat": _to_float(data.get("trans_fat")),
                            "cholesterol": _to_float(data.get("cholesterol")),
                            "sodium": _to_float(data.get("sodium")),
                            "dietary_fiber": _to_float(data.get("dietary_fiber")),
                            "sugars": _to_float(data.get("sugars")),
                            "iron": _to_float(data.get("iron")),
                        }

        grams = default_grams if default_grams is not None else self.serving_grams()
        return grams, {
            "calories": self.calories,
            "protein": self.protein,
            "carbs": self.carbs,
            "fat": self.fat,
            "saturated_fat": self.saturated_fat,
            "trans_fat": self.trans_fat,
            "cholesterol": self.cholesterol,
            "sodium": self.sodium,
            "dietary_fiber": self.dietary_fiber,
            "sugars": self.sugars,
            "iron": self.iron,
        }

    def to_per_100g(self) -> dict[str, float]:
        """Return kwargs compatible with `CosoriScaleClient.send_nutrition_profile`."""
        grams, values = self._select_scaling_source()
        scale = 100.0 / grams if grams > 0 else 1.0
        sodium_mg_100g = values["sodium"] * scale
        return {
            "calories_100g": values["calories"] * scale,
            "carbs_100g": values["carbs"] * scale,
            "protein_100g": values["protein"] * scale,
            "fat_100g": values["fat"] * scale,
            "salt_100g": sodium_mg_100g / 400.0,
            "sodium_mg_100g": sodium_mg_100g,
            "saturated_fat_100g": values["saturated_fat"] * scale,
            "trans_fat_100g": values["trans_fat"] * scale,
            "fiber_100g": values["dietary_fiber"] * scale,
            "sugars_100g": values["sugars"] * scale,
            "cholesterol_mg_100g": values["cholesterol"] * scale,
            "iron_mg_100g": values["iron"] * scale,
        }

    def summary(self) -> dict[str, Any]:
        """Compact JSON-safe summary suitable for API responses."""
        return {
            "name": self.name,
            "brand": self.brand,
            "barcode": self.barcode,
            "source": self.source,
            "food_id": self.food_id,
            "variant_id": self.variant_id,
            "serving_size": self.serving_size,
            "serving_unit": self.serving_unit,
            "per_100g": {k: round(v, 2) for k, v in self.to_per_100g().items()},
        }


class SparkyClient:
    """Async REST client for SparkyFitness using `x-api-key` authentication."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        verify_ssl: bool | None = None,
        barcode_provider_id: str | None = None,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        raw_url = base_url if base_url is not None else os.environ.get("SPARKY_URL", "")
        raw_token = token if token is not None else os.environ.get("SPARKY_TOKEN", "")

        self.base_url = _normalize_api_base(raw_url)
        self.token = raw_token.strip()
        self.barcode_provider_id = (
            barcode_provider_id
            if barcode_provider_id is not None
            else (os.environ.get("SPARKY_BARCODE_PROVIDER_ID", "").strip() or None)
        )
        self.verify_ssl = (
            verify_ssl
            if verify_ssl is not None
            else _parse_bool_env(os.environ.get("SPARKY_VERIFY_SSL"), default=True)
        )

        self._owns_client = client is None
        headers = {"Accept": "application/json"}
        if self.token:
            headers["x-api-key"] = self.token

        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            verify=self.verify_ssl,
            timeout=timeout,
        )

    async def __aenter__(self) -> SparkyClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying HTTP client if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    def _url(self, path: str) -> str:
        rel = path if path.startswith("/") else f"/{path}"
        if self._owns_client:
            return rel
        return f"{self.base_url}{rel}"

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["x-api-key"] = self.token
        return headers

    def _raise_for_status(self, response: httpx.Response) -> None:
        if 200 <= response.status_code < 300:
            return
        detail: Any
        try:
            detail = response.json()
            msg = str(detail.get("error") or detail.get("message") or response.text)
        except Exception:  # noqa: BLE001
            detail = response.text
            msg = response.text or response.reason_phrase

        if response.status_code in (401, 403):
            raise SparkyAuthError(f"SparkyFitness auth failed ({response.status_code}): {msg}")
        raise SparkyApiError(response.status_code, msg, detail=detail)

    async def lookup_barcode(
        self,
        barcode: str,
        *,
        provider_id: str | None = None,
    ) -> SparkyFood | None:
        """Look up a barcode via SparkyFitness (local DB first, then providers)."""
        clean = barcode.strip()
        if not clean:
            raise ValueError("Barcode cannot be empty")

        pid = provider_id if provider_id is not None else self.barcode_provider_id
        params = {"providerId": pid} if pid else None

        response = await self._client.get(
            self._url(f"/foods/barcode/{clean}"),
            params=params,
            headers=self._headers(),
        )
        if response.status_code == 404:
            return None
        self._raise_for_status(response)

        data = response.json()
        if not isinstance(data, dict):
            return None
        return SparkyFood.from_api_response(data, barcode=clean)

    async def search_foods(
        self,
        query: str,
        *,
        limit: int = 15,
        broad_match: bool = True,
    ) -> list[SparkyFood]:
        """Search SparkyFitness's local food library by name."""
        clean = (query or "").strip()
        if not clean:
            return []

        response = await self._client.get(
            self._url("/foods"),
            params={
                "name": clean,
                "broadMatch": "true" if broad_match else "false",
                "limit": limit,
            },
            headers=self._headers(),
        )
        self._raise_for_status(response)
        data = response.json()
        raw_list = data.get("searchResults", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        foods: list[SparkyFood] = []
        for item in raw_list:
            if isinstance(item, dict):
                parsed = SparkyFood.from_api_response(item)
                if parsed is not None:
                    foods.append(parsed)
        return foods

    async def get_recent_and_top_foods(
        self,
        *,
        limit: int = 10,
    ) -> dict[str, list[SparkyFood]]:
        """Fetch recent and most-used foods from SparkyFitness."""
        response = await self._client.get(
            self._url("/foods"),
            params={"limit": limit},
            headers=self._headers(),
        )
        self._raise_for_status(response)
        data = response.json()
        if not isinstance(data, dict):
            return {"recent": [], "top": []}

        def _parse_list(items: Any) -> list[SparkyFood]:
            out: list[SparkyFood] = []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        parsed = SparkyFood.from_api_response(item)
                        if parsed is not None:
                            out.append(parsed)
            return out

        return {
            "recent": _parse_list(data.get("recentFoods")),
            "top": _parse_list(data.get("topFoods")),
        }

    async def get_food_by_id(self, food_id: str) -> SparkyFood | None:
        """Fetch a single food by UUID from SparkyFitness."""
        clean = (food_id or "").strip()
        if not clean:
            raise ValueError("food_id cannot be empty")

        response = await self._client.get(
            self._url(f"/foods/{clean}"),
            headers=self._headers(),
        )
        if response.status_code == 404:
            return None
        self._raise_for_status(response)
        data = response.json()
        if not isinstance(data, dict):
            return None
        return SparkyFood.from_api_response(data)

    async def save_food(self, food: SparkyFood) -> SparkyFood:
        """Persist an external food into SparkyFitness's local library.

        SparkyFitness's `createFoodWithClient` inserts the default `food_variants`
        row from top-level fields (`serving_size`, `serving_unit`, `calories`,
        etc.) rather than from a nested `default_variant` object.
        """
        if food.food_id and food.variant_id:
            return food

        raw = dict(food.raw)
        raw_variant = raw.get("default_variant")
        if not isinstance(raw_variant, dict):
            raw_variant = {}
        variant_data = (
            raw_variant.get("data")
            if isinstance(raw_variant.get("data"), dict)
            else raw_variant
        )

        body: dict[str, Any] = {
            "name": food.name,
            "brand": food.brand,
            "barcode": food.barcode,
            "is_custom": bool(raw.get("is_custom", False)),
            "provider_type": raw.get("provider_type") or (
                food.source if food.source != "local" else None
            ),
            "provider_external_id": raw.get("provider_external_id"),
            "serving_size": food.serving_size,
            "serving_unit": food.serving_unit,
            "calories": food.calories,
            "protein": food.protein,
            "carbs": food.carbs,
            "fat": food.fat,
            "saturated_fat": food.saturated_fat,
            "trans_fat": food.trans_fat,
            "cholesterol": food.cholesterol,
            "sodium": food.sodium,
            "dietary_fiber": food.dietary_fiber,
            "sugars": food.sugars,
            "iron": food.iron,
            "source": raw_variant.get("source") or "imported",
        }

        for meta_key in (
            "image_url",
            "images",
            "provider_verified",
            "shared_with_public",
            "is_quick_food",
            "notes",
            "fruit_veg_legume_percent",
            "provider_nutriscore_grade",
            "nutri_score_category",
        ):
            if raw.get(meta_key) is not None:
                body[meta_key] = raw[meta_key]

        for extra_nutrient in (
            "polyunsaturated_fat",
            "monounsaturated_fat",
            "potassium",
            "vitamin_a",
            "vitamin_c",
            "calcium",
            "added_sugars",
            "caffeine_mg",
            "water_ml",
            "alcohol_g",
            "abv_percent",
            "glycemic_index",
            "custom_nutrients",
            "allergens",
            "traces",
        ):
            if variant_data.get(extra_nutrient) is not None:
                body[extra_nutrient] = variant_data[extra_nutrient]

        response = await self._client.post(
            self._url("/foods"),
            json=body,
            headers=self._headers(),
        )
        self._raise_for_status(response)
        saved = SparkyFood.from_api_response(response.json(), barcode=food.barcode)
        if saved is None:
            raise SparkyApiError(response.status_code, "POST /foods returned empty food")
        return saved

    async def get_meal_types(self) -> list[dict[str, Any]]:
        """Fetch available meal types from SparkyFitness."""
        response = await self._client.get(
            self._url("/meal-types"),
            headers=self._headers(),
        )
        self._raise_for_status(response)
        data = response.json()
        return data if isinstance(data, list) else []

    def build_entry_payload(
        self,
        food_obj: SparkyFood | dict[str, Any],
        weight_g: float,
        meal_type: str = "Snacks",
        *,
        entry_date: str | None = None,
        entry_time: str | None = None,
        client_id: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Build the JSON payload for `POST /api/food-entries`."""
        if weight_g <= 0:
            raise ValueError(f"weight_g must be positive (got {weight_g})")

        food = (
            food_obj
            if isinstance(food_obj, SparkyFood)
            else SparkyFood.from_api_response(food_obj)
        )
        if food is None:
            raise ValueError("Cannot build entry payload from empty food object")

        now = dt.datetime.now().astimezone()
        unit_norm = (food.serving_unit or "").strip().lower()
        factor = _UNIT_TO_GRAMS.get(unit_norm)
        if factor is not None:
            quantity = round(float(weight_g) / factor, 2 if factor > 1.0 else 1)
            unit = food.serving_unit
        else:
            quantity = round(float(weight_g), 1)
            unit = "g"

        payload: dict[str, Any] = {
            "quantity": quantity,
            "unit": unit,
            "entry_date": entry_date or now.strftime("%Y-%m-%d"),
            "entry_time": entry_time or now.strftime("%H:%M"),
            "client_id": client_id or str(uuid.uuid4()),
        }

        if _is_uuid(meal_type):
            payload["meal_type_id"] = meal_type
        else:
            payload["meal_type"] = meal_type

        if notes is not None and notes.strip():
            payload["notes"] = notes.strip()

        if food.food_id and food.variant_id:
            payload["food_id"] = food.food_id
            payload["variant_id"] = food.variant_id
        else:
            # Inline snapshot expects per-serving values (server scales by quantity/unit).
            payload.update(
                {
                    "food_name": food.name,
                    "brand_name": food.brand,
                    "serving_size": food.serving_size,
                    "serving_unit": food.serving_unit,
                    "calories": food.calories,
                    "protein": food.protein,
                    "carbs": food.carbs,
                    "fat": food.fat,
                    "saturated_fat": food.saturated_fat,
                    "trans_fat": food.trans_fat,
                    "cholesterol": food.cholesterol,
                    "sodium": food.sodium,
                    "dietary_fiber": food.dietary_fiber,
                    "sugars": food.sugars,
                    "iron": food.iron,
                }
            )

        return payload

    async def log_entry(
        self,
        food_obj: SparkyFood | dict[str, Any],
        weight_g: float,
        meal_type: str = "Snacks",
        *,
        entry_date: str | None = None,
        entry_time: str | None = None,
        auto_save_external: bool = True,
        client_id: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Log a weighed food entry to SparkyFitness via `POST /api/food-entries`."""
        food = (
            food_obj
            if isinstance(food_obj, SparkyFood)
            else SparkyFood.from_api_response(food_obj)
        )
        if food is None:
            raise ValueError("Cannot log entry for empty food object")

        if auto_save_external and not (food.food_id and food.variant_id):
            try:
                food = await self.save_food(food)
            except SparkyError as err:
                _LOGGER.warning(
                    "Could not save external food %r (%s); falling back to inline snapshot",
                    food.name,
                    err,
                )

        payload = self.build_entry_payload(
            food,
            weight_g,
            meal_type,
            entry_date=entry_date,
            entry_time=entry_time,
            client_id=client_id,
            notes=notes,
        )
        response = await self._client.post(
            self._url("/food-entries"),
            json=payload,
            headers=self._headers(),
        )
        self._raise_for_status(response)
        result = response.json()
        return result if isinstance(result, dict) else {"result": result}
