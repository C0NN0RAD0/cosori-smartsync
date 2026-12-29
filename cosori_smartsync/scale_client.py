"""Pure BLE protocol & async client for the Cosori Smart Nutrition Scale (VSV3 / CNS-R002S-S).

This module has zero HTTP / FastAPI dependencies and accepts either a Bluetooth
MAC address string or a Bleak ``BLEDevice`` instance so it can be embedded in
the standalone FastAPI bridge service or a Home Assistant integration.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
import datetime as dt
import hashlib
import inspect
import logging
import math
import os
import secrets
import time
from typing import Any

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# GATT UUIDs (VeSync VSV3 custom service)
# ---------------------------------------------------------------------------
SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"
EXTRA_UUID = "0000fff3-0000-1000-8000-00805f9b34fb"
VESYNC_MANUFACTURER_ID = 0x06D0

# Maps BLE device address (lowercase — UUID on macOS, MAC on Linux) -> real MAC / RSSI
_DISCOVERED_MACS: dict[str, str] = {}
_DISCOVERED_RSSIS: dict[str, int] = {}

# ---------------------------------------------------------------------------
# VSV3 Framing Constants
# ---------------------------------------------------------------------------
FRAME_MAGIC = 0xA5
FLAGS_REQUEST = 0x23
FLAGS_RESPONSE = 0x13
FLAGS_PUSH = 0x03
CMD_VERSION = 0x01

MIN_FRAME_LEN = 11
MAX_FRAME_LEN = 8192

# ---------------------------------------------------------------------------
# VSV3 Command IDs (uint16 little-endian at frame bytes 7..8)
# ---------------------------------------------------------------------------
CMD_KEY_NEGOTIATION = 0x4201
CMD_BIND = 0x4202
CMD_SET_UNIT_CONFIG = 0x4102
CMD_SET_PRESETS = 0x4440
CMD_QUERY_QUICK_FOOD = 0x4443
CMD_QUERY_PRESETS = CMD_QUERY_QUICK_FOOD
CMD_SET_FOOD_CONTEXT = 0x4444
CMD_QUERY_OFFLINE_HISTORY = 0x4446
CMD_QUERY_LANGUAGE = 0x4448
CMD_BUTTON_REPORT = 0x444A
CMD_SET_SAVE_STATE = 0x444C
CMD_SET_TIME = 0xA081
CMD_QUERY_BATTERY = 0xA100
CMD_SET_STANDBY = 0xA104
CMD_WAKE_EVENT = 0xA178
CMD_UNIT_REPORT = 0xA182
CMD_LIVE_MEASUREMENT = 0xA187
CMD_QUERY_STATUS = 0xA188

# ---------------------------------------------------------------------------
# Units & Nutrition Field Order
# ---------------------------------------------------------------------------
WEIGHT_UNIT_CODES: dict[int, str] = {
    0x0000: "oz",
    0x0001: "lb:oz",
    0x0002: "g",
    0x0103: "mL water",
    0x0203: "mL milk",
    0x0104: "fl oz water",
    0x0204: "fl oz milk",
}

UNIT_BITMASK_BITS: dict[str, int] = {
    "oz": 0x01,
    "lb:oz": 0x02,
    "g": 0x04,
    "mL water": 0x08,
    "mL milk": 0x10,
    "fl oz water": 0x20,
    "fl oz milk": 0x40,
}
ALL_UNITS_MASK = 0x007F

_UNIT_ALIASES: dict[str, str] = {
    "oz": "oz",
    "lb:oz": "lb:oz",
    "lb": "lb:oz",
    "lbs": "lb:oz",
    "g": "g",
    "grams": "g",
    "ml": "mL water",
    "ml water": "mL water",
    "ml milk": "mL milk",
    "fl oz": "fl oz water",
    "floz": "fl oz water",
    "fl oz water": "fl oz water",
    "fl oz milk": "fl oz milk",
}
_UNIT_NAME_TO_CODE: dict[str, int] = {name: code for code, name in WEIGHT_UNIT_CODES.items()}


def encode_standby_seconds(seconds: int) -> bytes:
    """Encode CMD_SET_STANDBY (0xA104) auto-sleep timer in seconds (30..1800)."""
    val = int(seconds)
    if val < 30 or val > 1800:
        raise ValueError(f"Standby timeout must be 30..1800 seconds (got {seconds})")
    return val.to_bytes(2, "little")


def encode_unit_config(unit_mask: int) -> bytes:
    """Encode CMD_SET_UNIT_CONFIG (0x4102) enabled unit bitmask (1..0x007F)."""
    val = int(unit_mask)
    if val < 1 or val > ALL_UNITS_MASK:
        raise ValueError(f"Unit bitmask must be 1..0x{ALL_UNITS_MASK:04X} (got {unit_mask!r})")
    return val.to_bytes(2, "little")


def encode_unit_code(unit: str) -> tuple[str, bytes]:
    """Resolve a unit name/alias and encode its 2-byte CMD_UNIT_REPORT (0xA182) payload."""
    key = (unit or "").strip().lower()
    canonical = _UNIT_ALIASES.get(key)
    if canonical is None:
        supported = ", ".join(UNIT_BITMASK_BITS.keys())
        raise ValueError(f"Unsupported unit {unit!r}. Choose one of: {supported}")
    return canonical, _UNIT_NAME_TO_CODE[canonical].to_bytes(2, "little")

NUTRIENT_ORDER: tuple[str, ...] = (
    "calories_kcal",
    "protein_g",
    "total_fat_g",
    "saturated_fat_g",
    "trans_fat_g",
    "total_carbs_g",
    "dietary_fiber_g",
    "sugars_g",
    "cholesterol_mg",
    "sodium_mg",
    "iron_mg",
)

_OZ_TO_G = 28.349523125
_FL_OZ_TO_G = 29.5735295625
_MAX_FOOD_NAME_LEN = 20
_ZERO_IV = bytes(16)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class CosoriScaleError(Exception):
    """Base error for Cosori scale communication failures."""


class CosoriConnectionError(CosoriScaleError):
    """Raised when BLE connection or characteristic discovery fails."""


class CosoriNotConnectedError(CosoriScaleError):
    """Raised when a command is attempted while disconnected."""


class CosoriProtocolError(CosoriScaleError):
    """Raised when a VSV3 frame or handshake response is invalid."""


class CosoriTimeoutError(CosoriScaleError):
    """Raised when awaiting a VSV3 response times out."""


# ---------------------------------------------------------------------------
# Pure Framing Helpers
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class VSV3Frame:
    """Decoded outer VSV3 physical frame (payload still raw/encrypted)."""

    flags: int
    sequence: int
    command: int
    key_type: int
    payload: bytes
    raw: bytes
    command_version: int = CMD_VERSION
    sub_index: int = 0

    @property
    def is_response(self) -> bool:
        """True if this frame is a reply/ACK (flags bit 0x10 set)."""
        return bool(self.flags & 0x10)

    @property
    def checksum_ok(self) -> bool:
        """True if the outer additive checksum is valid."""
        return checksum_ok(self.raw)


def checksum_byte(frame_with_zero_checksum: bytes | bytearray) -> int:
    """Compute byte 5 for a frame whose byte 5 is currently 0x00."""
    return (0xFF - (sum(frame_with_zero_checksum) & 0xFF)) & 0xFF


def checksum_ok(frame: bytes | bytearray) -> bool:
    """Validate that sum(frame) mod 256 == 0xFF and length >= 11."""
    return len(frame) >= MIN_FRAME_LEN and (sum(frame) & 0xFF) == 0xFF


def build_frame(
    *,
    command: int,
    sequence: int,
    payload: bytes = b"",
    key_type: int = 1,
    flags: int = FLAGS_REQUEST,
    command_version: int = CMD_VERSION,
    sub_index: int = 0,
) -> bytes:
    """Build a complete VSV3 physical frame with header and checksum."""
    length_field = 5 + len(payload)
    frame = bytearray(MIN_FRAME_LEN + len(payload))
    frame[0] = FRAME_MAGIC
    frame[1] = flags & 0xFF
    frame[2] = sequence & 0xFF
    frame[3:5] = length_field.to_bytes(2, "little")
    frame[5] = 0
    frame[6] = command_version & 0xFF
    frame[7:9] = command.to_bytes(2, "little")
    frame[9] = sub_index & 0xFF
    frame[10] = key_type & 0xFF
    frame[11:] = payload
    frame[5] = checksum_byte(frame)
    return bytes(frame)


def decode_frame(raw: bytes) -> VSV3Frame:
    """Decode a complete VSV3 physical frame without decrypting its payload."""
    if len(raw) < MIN_FRAME_LEN:
        raise ValueError(f"VSV3 frame is too short ({len(raw)} bytes)")
    if raw[0] != FRAME_MAGIC:
        raise ValueError(f"VSV3 frame does not start with 0xA5 (got 0x{raw[0]:02X})")

    expected_len = int.from_bytes(raw[3:5], "little") + 6
    if len(raw) != expected_len:
        raise ValueError(
            f"VSV3 frame length mismatch: got {len(raw)}, expected {expected_len}"
        )

    return VSV3Frame(
        flags=raw[1],
        sequence=raw[2],
        command=int.from_bytes(raw[7:9], "little"),
        key_type=raw[10],
        payload=bytes(raw[11:]),
        raw=bytes(raw),
        command_version=raw[6],
        sub_index=raw[9],
    )


def pop_frames(buffer: bytearray) -> list[bytes]:
    """Extract all complete VSV3 frames from a streaming RX buffer."""
    frames: list[bytes] = []
    while buffer:
        try:
            start = buffer.index(FRAME_MAGIC)
        except ValueError:
            buffer.clear()
            break

        if start:
            del buffer[:start]

        if len(buffer) < 6:
            break

        length_field = int.from_bytes(buffer[3:5], "little")
        total = length_field + 6
        if total < MIN_FRAME_LEN or total > MAX_FRAME_LEN:
            del buffer[0]
            continue

        if len(buffer) < total:
            break

        frames.append(bytes(buffer[:total]))
        del buffer[:total]

    return frames


# ---------------------------------------------------------------------------
# Pure Crypto & MAC Helpers
# ---------------------------------------------------------------------------
def is_mac_address(value: str) -> bool:
    """Return True if value looks like a 6-byte Bluetooth MAC address."""
    clean = value.replace(":", "").replace("-", "").strip()
    if len(clean) != 12:
        return False
    try:
        bytes.fromhex(clean)
    except ValueError:
        return False
    return True


def parse_mac_reversed(mac_address: str) -> bytes:
    """Validate a 6-byte MAC address string and return reversed raw bytes."""
    clean = mac_address.replace(":", "").replace("-", "").strip()
    if len(clean) != 12:
        raise ValueError(f"Invalid Bluetooth MAC address: {mac_address!r}")
    try:
        raw = bytes.fromhex(clean)
    except ValueError as err:
        raise ValueError(f"Invalid Bluetooth MAC address: {mac_address!r}") from err
    return raw[::-1]


def extract_mac_from_manufacturer_data(
    manufacturer_data: Mapping[int, bytes] | None,
) -> str | None:
    """Extract the scale's real 6-byte MAC from VeSync BLE manufacturer data (0x06D0).

    Cosori/VeSync nutrition scales broadcast ``0x32`` followed by their 6-byte
    MAC address in little-endian (reversed) byte order under company ID ``0x06D0``.
    """
    if not manufacturer_data:
        return None
    raw = manufacturer_data.get(VESYNC_MANUFACTURER_ID)
    if not raw or len(raw) < 7 or raw[0] != 0x32:
        return None
    mac_bytes = raw[1:7][::-1]
    if mac_bytes in (bytes(6), b"\xff" * 6):
        return None
    return ":".join(f"{b:02X}" for b in mac_bytes)


def discovered_mac_for(device_or_address: str | BLEDevice) -> str | None:
    """Return the cached real MAC discovered via BLE manufacturer data, if any."""
    addr = (
        device_or_address.address
        if isinstance(device_or_address, BLEDevice)
        else device_or_address
    )
    if not addr:
        return None
    return _DISCOVERED_MACS.get(addr.lower())


def discovered_rssi_for(device_or_address: str | BLEDevice) -> int | None:
    """Return the latest cached BLE advertisement RSSI (dBm), if known."""
    addr = (
        device_or_address.address
        if isinstance(device_or_address, BLEDevice)
        else device_or_address
    )
    if not addr:
        return None
    return _DISCOVERED_RSSIS.get(addr.lower())


def derive_k1(shared_secret: int, reversed_raw_mac: bytes) -> bytes:
    """Derive the 16-byte VSV3 K1 session key."""
    material = str(shared_secret).encode("ascii") + b"," + reversed_raw_mac
    return hashlib.sha256(material).digest()[:16]


def aes_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """AES-128-CBC encrypt with PKCS7 padding."""
    if not plaintext:
        return b""
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def aes_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """AES-128-CBC decrypt with PKCS7 padding."""
    if not ciphertext:
        return b""
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _is_prime(value: int) -> bool:
    if value < 2:
        return False
    if value % 2 == 0:
        return value == 2
    divisor = 3
    limit = math.isqrt(value)
    while divisor <= limit:
        if value % divisor == 0:
            return False
        divisor += 2
    return True


def random_prime(low: int = 40000, high: int = 46340) -> int:
    """Generate a random prime in the VSV3 LOW_SECURITY Diffie-Hellman range."""
    rng = secrets.SystemRandom()
    while True:
        candidate = rng.randint(low, high)
        if _is_prime(candidate):
            return candidate


def _local_tz_byte() -> int:
    try:
        time.tzset()
    except AttributeError:
        pass
    offset = dt.datetime.now().astimezone().utcoffset() or dt.timedelta()
    return int(offset.total_seconds() / 3600) & 0xFF


def build_key_negotiation_payload(
    reversed_mac: bytes,
    prime: int,
    base: int,
    client_public: int,
    *,
    epoch: int | None = None,
    tz_byte: int | None = None,
) -> bytes:
    """Build plaintext payload for CMD_KEY_NEGOTIATION (0x4201)."""
    ts = (int(time.time()) if epoch is None else epoch) & 0xFFFFFFFF
    tz = (_local_tz_byte() if tz_byte is None else tz_byte) & 0xFF
    return (
        ts.to_bytes(4, "little")
        + bytes([tz, len(reversed_mac)])
        + reversed_mac
        + prime.to_bytes(2, "little")
        + bytes([base & 0xFF])
        + client_public.to_bytes(2, "little")
    )


def build_bind_payload(reversed_mac: bytes, session_iv: bytes) -> bytes:
    """Build plaintext payload for CMD_BIND (0x4202)."""
    if len(session_iv) != 16:
        raise ValueError(f"session_iv must be 16 bytes, got {len(session_iv)}")
    return bytes([len(reversed_mac)]) + reversed_mac + bytes([len(session_iv)]) + session_iv


# ---------------------------------------------------------------------------
# Nutrition, Weight & Button Codecs
# ---------------------------------------------------------------------------
def _u24le(data: bytes) -> int:
    if len(data) != 3:
        raise ValueError("uint24 requires exactly 3 bytes")
    return data[0] | (data[1] << 8) | (data[2] << 16)


def _put_u24le(value: int) -> bytes:
    if not 0 <= value <= 0xFFFFFF:
        raise ValueError(f"Value {value} does not fit in uint24")
    return bytes((value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF))


def _tenths(value: float) -> int:
    return max(0, int(round(float(value) * 10.0)))


@dataclass(frozen=True, slots=True)
class NutritionValues:
    """Absolute nutrition totals displayed on the scale (11 fields)."""

    calories_kcal: float = 0.0
    protein_g: float = 0.0
    total_fat_g: float = 0.0
    saturated_fat_g: float = 0.0
    trans_fat_g: float = 0.0
    total_carbs_g: float = 0.0
    dietary_fiber_g: float = 0.0
    sugars_g: float = 0.0
    cholesterol_mg: float = 0.0
    sodium_mg: float = 0.0
    iron_mg: float = 0.0

    def as_dict(self) -> dict[str, float]:
        """Return a serializable dictionary of nutrient values."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class NutritionProfile:
    """Per-100g nutrition profile for a food item."""

    name: str = "Food"
    calories_100g: float = 0.0
    carbs_100g: float = 0.0
    protein_100g: float = 0.0
    fat_100g: float = 0.0
    salt_100g: float = 0.0
    sodium_mg_100g: float | None = None
    saturated_fat_100g: float = 0.0
    trans_fat_100g: float = 0.0
    fiber_100g: float = 0.0
    sugars_100g: float = 0.0
    cholesterol_mg_100g: float = 0.0
    iron_mg_100g: float = 0.0

    @property
    def effective_sodium_mg_100g(self) -> float:
        """Sodium in mg per 100g (converts UK salt g -> sodium mg via * 400)."""
        if self.sodium_mg_100g is not None:
            return self.sodium_mg_100g
        return self.salt_100g * 400.0

    def scaled_for_weight(self, weight_g: float) -> NutritionValues:
        """Scale all per-100g nutrients to the given weight in grams."""
        factor = max(0.0, float(weight_g)) / 100.0
        return NutritionValues(
            calories_kcal=self.calories_100g * factor,
            protein_g=self.protein_100g * factor,
            total_fat_g=self.fat_100g * factor,
            saturated_fat_g=self.saturated_fat_100g * factor,
            trans_fat_g=self.trans_fat_100g * factor,
            total_carbs_g=self.carbs_100g * factor,
            dietary_fiber_g=self.fiber_100g * factor,
            sugars_g=self.sugars_100g * factor,
            cholesterol_mg=self.cholesterol_mg_100g * factor,
            sodium_mg=self.effective_sodium_mg_100g * factor,
            iron_mg=self.iron_mg_100g * factor,
        )


def encode_nutrition(values: NutritionValues) -> bytes:
    """Encode 11 nutrient totals into the fixed 33-byte scale nutrition block."""
    mapping = values.as_dict()
    out = bytearray()
    for name in NUTRIENT_ORDER:
        out += _put_u24le(_tenths(mapping[name]))
    return bytes(out)


def decode_nutrition(data: bytes) -> NutritionValues:
    """Decode a 33-byte scale nutrition block into NutritionValues."""
    if len(data) != 33:
        raise ValueError(f"Nutrition block must be 33 bytes, got {len(data)}")
    values = [_u24le(data[i : i + 3]) / 10.0 for i in range(0, 33, 3)]
    return NutritionValues(**dict(zip(NUTRIENT_ORDER, values, strict=True)))


def _truncate_utf8(text: str, max_bytes: int = _MAX_FOOD_NAME_LEN) -> bytes:
    """Truncate text safely on UTF-8 character boundaries to <= max_bytes."""
    raw = text.encode("utf-8")
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
        while raw:
            try:
                raw.decode("utf-8")
                break
            except UnicodeDecodeError:
                raw = raw[:-1]
    return raw


def encode_food_context(name: str, nutrition: NutritionValues) -> bytes:
    """Encode plaintext payload for CMD_SET_FOOD_CONTEXT (0x4444).

    Truncates safely on UTF-8 character boundaries so the encoded name never
    exceeds `_MAX_FOOD_NAME_LEN` (20) bytes.
    """
    raw = _truncate_utf8(name, _MAX_FOOD_NAME_LEN)
    return bytes([len(raw)]) + raw + encode_nutrition(nutrition)


def decode_food_context(data: bytes) -> tuple[str, NutritionValues]:
    """Decode plaintext payload from CMD_SET_FOOD_CONTEXT (0x4444)."""
    if not data:
        raise ValueError("Food context payload is empty")
    name_len = data[0]
    expected = 1 + name_len + 33
    if len(data) != expected:
        raise ValueError(
            f"Food context payload length mismatch: got {len(data)}, expected {expected}"
        )
    name = data[1 : 1 + name_len].decode("utf-8", "replace")
    nutrition = decode_nutrition(data[1 + name_len : expected])
    return name, nutrition


@dataclass(frozen=True, slots=True)
class Measurement:
    """Decoded live weight/volume reading from CMD_LIVE_MEASUREMENT (0xA187)."""

    value: float
    unit: str
    weight_g: float
    stable: bool
    raw_unit_code: int


def parse_measurement(payload: bytes) -> Measurement:
    """Parse the 7-byte measurement payload from 0xA187 (or prefix of 0xA188)."""
    if len(payload) < 7:
        raise ValueError(f"Measurement payload is too short ({len(payload)} bytes)")
    raw = _u24le(payload[1:4])
    code = int.from_bytes(payload[4:6], "little")
    unit = WEIGHT_UNIT_CODES.get(code, f"0x{code:04x}")
    divisor = 10.0 if unit in {"g", "mL water", "mL milk"} else 100.0
    value = raw / divisor
    if payload[0] == 1:
        value = -value

    if unit in {"g", "mL water", "mL milk"}:
        weight_g = value
    elif unit == "oz":
        weight_g = value * _OZ_TO_G
    elif unit in {"fl oz water", "fl oz milk"}:
        weight_g = value * _FL_OZ_TO_G
    else:
        weight_g = value

    return Measurement(
        value=value,
        unit=unit,
        weight_g=weight_g,
        stable=payload[6] == 1,
        raw_unit_code=code,
    )


@dataclass(frozen=True, slots=True)
class ButtonEvent:
    """Decoded physical button report from CMD_BUTTON_REPORT (0x444A)."""

    tick: bool
    left: bool
    right: bool


def parse_button_event(payload: bytes) -> ButtonEvent:
    """Parse the 3-byte button report payload from 0x444A."""
    if len(payload) < 3:
        raise ValueError(f"Button report payload is too short ({len(payload)} bytes)")
    return ButtonEvent(
        tick=payload[0] == 1,
        left=payload[1] == 1,
        right=payload[2] == 1,
    )


@dataclass(frozen=True, slots=True)
class ScalePreset:
    """A built-in or saved quick-food preset stored on the Cosori scale (0x4443)."""

    slot_id: int
    name: str
    reference_weight_g: float
    nutrition: NutritionValues

    def to_per_100g(self) -> dict[str, float]:
        """Scale preset nutrient values to per-100g equivalents."""
        ref = self.reference_weight_g if self.reference_weight_g > 0 else 100.0
        factor = 100.0 / ref
        sodium_mg = round(self.nutrition.sodium_mg * factor, 1)
        return {
            "calories_100g": round(self.nutrition.calories_kcal * factor, 1),
            "carbs_100g": round(self.nutrition.total_carbs_g * factor, 1),
            "protein_100g": round(self.nutrition.protein_g * factor, 1),
            "fat_100g": round(self.nutrition.total_fat_g * factor, 1),
            "salt_100g": round(sodium_mg / 400.0, 2),
            "sodium_mg_100g": sodium_mg,
            "saturated_fat_100g": round(self.nutrition.saturated_fat_g * factor, 1),
            "trans_fat_100g": round(self.nutrition.trans_fat_g * factor, 1),
            "fiber_100g": round(self.nutrition.dietary_fiber_g * factor, 1),
            "sugars_100g": round(self.nutrition.sugars_g * factor, 1),
            "cholesterol_mg_100g": round(self.nutrition.cholesterol_mg * factor, 1),
            "iron_mg_100g": round(self.nutrition.iron_mg * factor, 1),
        }

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of this preset."""
        return {
            "slot_id": self.slot_id,
            "name": self.name,
            "reference_weight_g": round(self.reference_weight_g, 1),
            "per_100g": self.to_per_100g(),
        }


def parse_presets_page(payload: bytes) -> tuple[int, int, list[ScalePreset]]:
    """Decode a CMD_QUERY_PRESETS (0x4443) response page.

    Wire format verified from live capture:
      page (u8), total_pages (u8), count (u8), followed by `count` records of:
        slot_id (u8), name_len (u8), name (UTF-8), ref_weight_tenths (u24 LE),
        nutrition (11 x u24 LE in tenths = 33 bytes).
    """
    if len(payload) < 3:
        raise CosoriProtocolError(f"0x4443 preset payload too short ({len(payload)} bytes)")
    page, total_pages, count = payload[0], payload[1], payload[2]
    pos = 3
    presets: list[ScalePreset] = []
    for _ in range(count):
        if pos + 2 > len(payload):
            raise CosoriProtocolError("Truncated 0x4443 preset entry header")
        slot_id = payload[pos]
        name_len = payload[pos + 1]
        pos += 2
        if pos + name_len + 3 + 33 > len(payload):
            raise CosoriProtocolError("Truncated 0x4443 preset entry body")
        name = payload[pos : pos + name_len].decode("utf-8", "replace")
        pos += name_len
        ref_weight_g = _u24le(payload[pos : pos + 3]) / 10.0
        pos += 3
        nutrition = decode_nutrition(payload[pos : pos + 33])
        pos += 33
        presets.append(
            ScalePreset(
                slot_id=slot_id,
                name=name,
                reference_weight_g=ref_weight_g,
                nutrition=nutrition,
            )
        )
    return page, total_pages, presets


def encode_presets_page(
    presets: Sequence[ScalePreset],
    *,
    page: int = 1,
    total_pages: int = 1,
) -> bytes:
    """Encode a CMD_SET_PRESETS (0x4440) request page.

    Wire format verified from live capture (`Cosori exp2.json`):
      page (u8), total_pages (u8), count (u8), followed by `count` records of:
        slot_id (u8), name_len (u8), name (UTF-8 <= 20B),
        ref_weight_tenths (u24 LE), nutrition (11 x u24 LE in tenths = 33B).
    """
    out = bytearray((page & 0xFF, total_pages & 0xFF, len(presets) & 0xFF))
    for preset in presets:
        name_bytes = _truncate_utf8(preset.name, _MAX_FOOD_NAME_LEN)
        out.append(preset.slot_id & 0xFF)
        out.append(len(name_bytes))
        out.extend(name_bytes)
        out.extend(_put_u24le(_tenths(preset.reference_weight_g)))
        out.extend(encode_nutrition(preset.nutrition))
    return bytes(out)


def encode_offline_history_request(page: int = 1, since_epoch: int = 0) -> bytes:
    """Encode plaintext payload for CMD_QUERY_OFFLINE_HISTORY (0x4446)."""
    return bytes([page & 0xFF]) + (int(since_epoch) & 0xFFFFFFFF).to_bytes(4, "little")


@dataclass(frozen=True, slots=True)
class OfflineHistoryRecord:
    """A saved weighing logged on the Cosori scale while disconnected (0x4446)."""

    record_id: int
    name: str
    weight_g: float
    value: float
    unit: str
    unit_code: int
    timestamp: int
    nutrition: NutritionValues

    @property
    def record_key(self) -> str:
        """Stable deduplication key combining unix timestamp and scale record ID."""
        return f"{self.timestamp}:{self.record_id}"

    @property
    def logged_at(self) -> dt.datetime:
        """UTC timestamp when the weighing was confirmed on the scale."""
        return dt.datetime.fromtimestamp(self.timestamp, tz=dt.timezone.utc)

    def to_per_100g(self) -> dict[str, float]:
        """Scale recorded nutrient totals to per-100g equivalents."""
        factor = (100.0 / self.weight_g) if self.weight_g > 0 else 0.0
        sodium_mg = round(self.nutrition.sodium_mg * factor, 1)
        return {
            "calories_100g": round(self.nutrition.calories_kcal * factor, 1),
            "carbs_100g": round(self.nutrition.total_carbs_g * factor, 1),
            "protein_100g": round(self.nutrition.protein_g * factor, 1),
            "fat_100g": round(self.nutrition.total_fat_g * factor, 1),
            "salt_100g": round(sodium_mg / 400.0, 2),
            "sodium_mg_100g": sodium_mg,
            "saturated_fat_100g": round(self.nutrition.saturated_fat_g * factor, 1),
            "trans_fat_100g": round(self.nutrition.trans_fat_g * factor, 1),
            "fiber_100g": round(self.nutrition.dietary_fiber_g * factor, 1),
            "sugars_100g": round(self.nutrition.sugars_g * factor, 1),
            "cholesterol_mg_100g": round(self.nutrition.cholesterol_mg * factor, 1),
            "iron_mg_100g": round(self.nutrition.iron_mg * factor, 1),
        }

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of this offline weighing record."""
        return {
            "record_key": self.record_key,
            "record_id": self.record_id,
            "name": self.name,
            "weight_g": round(self.weight_g, 1),
            "value": round(self.value, 1),
            "unit": self.unit,
            "timestamp": self.timestamp,
            "logged_at": self.logged_at.isoformat(),
            "totals": {
                "calories_kcal": round(self.nutrition.calories_kcal, 1),
                "carbs_g": round(self.nutrition.total_carbs_g, 1),
                "protein_g": round(self.nutrition.protein_g, 1),
                "fat_g": round(self.nutrition.total_fat_g, 1),
                "salt_g": round(self.nutrition.sodium_mg / 400.0, 2),
                "sodium_mg": round(self.nutrition.sodium_mg, 1),
            },
            "per_100g": self.to_per_100g(),
        }


def parse_offline_history_page(payload: bytes) -> tuple[int, int, list[OfflineHistoryRecord]]:
    """Decode a CMD_QUERY_OFFLINE_HISTORY (0x4446) response page.

    Wire format verified from live 159-byte capture:
      page (u8), total_pages (u8), followed by repeating records until EOF:
        record_id (u16 LE), weight_raw (u24 LE), name_len (u8),
        name (UTF-8[name_len]), nutrition (11 x u24 LE = 33B),
        timestamp (u32 LE), unit_code (u16 LE).
    """
    if len(payload) < 2:
        raise CosoriProtocolError(
            f"0x4446 offline history payload too short ({len(payload)} bytes)"
        )
    page, total_pages = payload[0], payload[1]
    pos = 2
    records: list[OfflineHistoryRecord] = []
    while pos < len(payload):
        if pos + 6 > len(payload):
            raise CosoriProtocolError("Truncated 0x4446 offline history record header")
        record_id = int.from_bytes(payload[pos : pos + 2], "little")
        weight_raw = _u24le(payload[pos + 2 : pos + 5])
        name_len = payload[pos + 5]
        pos += 6
        if pos + name_len + 33 + 6 > len(payload):
            raise CosoriProtocolError("Truncated 0x4446 offline history record body")
        name = payload[pos : pos + name_len].decode("utf-8", "replace")
        pos += name_len
        nutrition = decode_nutrition(payload[pos : pos + 33])
        pos += 33
        timestamp = int.from_bytes(payload[pos : pos + 4], "little")
        unit_code = int.from_bytes(payload[pos + 4 : pos + 6], "little")
        pos += 6

        unit = WEIGHT_UNIT_CODES.get(unit_code, f"0x{unit_code:04x}")
        divisor = 10.0 if unit in {"g", "mL water", "mL milk"} else 100.0
        value = weight_raw / divisor
        if unit in {"g", "mL water", "mL milk"}:
            weight_g = value
        elif unit == "oz":
            weight_g = value * _OZ_TO_G
        elif unit in {"fl oz water", "fl oz milk"}:
            weight_g = value * _FL_OZ_TO_G
        else:
            weight_g = value

        records.append(
            OfflineHistoryRecord(
                record_id=record_id,
                name=name,
                weight_g=weight_g,
                value=value,
                unit=unit,
                unit_code=unit_code,
                timestamp=timestamp,
                nutrition=nutrition,
            )
        )
    return page, total_pages, records


# ---------------------------------------------------------------------------
# Async BLE Client
# ---------------------------------------------------------------------------
class CosoriScaleClient:
    """Async Bleak client for the Cosori Smart Nutrition Scale (VSV3)."""

    def __init__(
        self,
        device_or_address: str | BLEDevice,
        *,
        mac_address: str | None = None,
        on_tick_confirm: Callable[[float], Any] | None = None,
        on_weight: Callable[[Measurement], Any] | None = None,
        on_preset_select: Callable[[ScalePreset], Any] | None = None,
        on_disconnect: Callable[[], Any] | None = None,
        keepalive_interval: float = 0.15,
        min_push_interval: float = 0.075,
    ) -> None:
        self._device_or_address = device_or_address
        self._mac_address = self._resolve_mac_address(device_or_address, mac_address)
        self._mac_reversed = parse_mac_reversed(self._mac_address)

        self._on_tick_confirm = on_tick_confirm
        self._on_weight = on_weight
        self._on_preset_select = on_preset_select
        self._on_disconnect = on_disconnect
        self._keepalive_interval = keepalive_interval
        self._min_push_interval = min_push_interval
        self._last_push_monotonic: float = 0.0
        self._last_push_warn_monotonic: float = 0.0

        # Public telemetry state
        self.latest_weight_g: float | None = None
        self.is_stable: bool = False
        self.latest_unit: str | None = None
        self.last_updated: dt.datetime | None = None
        self.battery_percent: int | None = None
        self.standby_seconds: int | None = None
        self.rssi: int | None = discovered_rssi_for(device_or_address)
        self.presets: list[ScalePreset] = []
        self.offline_history: list[OfflineHistoryRecord] = []
        self.active_preset_index: int | None = None

        # BLE & session state
        self._client: BleakClient | None = None
        self._write_char: Any = None
        self._ready: bool = False
        self._sequence: int = 0
        self._rx_buffer = bytearray()
        self._pending: dict[tuple[int, int], asyncio.Future[bytes]] = {}
        self._command_lock = asyncio.Lock()
        self._k1: bytes | None = None
        self._session_iv: bytes | None = None

        # Active nutrition display state
        self._active_profile: NutritionProfile | None = None
        self._weight_changed_event = asyncio.Event()
        self._nutrition_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _resolve_mac_address(
        device_or_address: str | BLEDevice,
        mac_address: str | None,
    ) -> str:
        if mac_address is not None:
            parse_mac_reversed(mac_address)
            return mac_address.upper()

        addr = (
            device_or_address.address
            if isinstance(device_or_address, BLEDevice)
            else device_or_address
        )
        if is_mac_address(addr):
            return addr.upper()

        cached = _DISCOVERED_MACS.get(addr.lower())
        if cached is not None:
            return cached

        raise ValueError(
            f"Cannot derive a 6-byte Bluetooth MAC address from {addr!r}. "
            "macOS CoreBluetooth hides real MAC addresses behind UUIDs; pass "
            "mac_address='AA:BB:CC:DD:EE:FF' (your scale's real MAC) explicitly."
        )

    @property
    def _ble_connected(self) -> bool:
        """True if the underlying BLE GATT link is up (including during handshake)."""
        return bool(self._client and self._client.is_connected)

    @property
    def connected(self) -> bool:
        """True if BLE is connected and VSV3 handshake (K1/IV) is complete."""
        return bool(self._client and self._client.is_connected and self._ready)

    @property
    def active_profile(self) -> NutritionProfile | None:
        """The currently displayed per-100g nutrition profile, if any."""
        return self._active_profile

    async def __aenter__(self) -> CosoriScaleClient:
        await self.connect()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.disconnect()

    @classmethod
    async def discover(
        cls,
        *,
        timeout: float = 10.0,
        name_substring: str = "COSORI",
        address: str | None = None,
    ) -> BLEDevice | None:
        """Scan for a nearby Cosori nutrition scale and return as soon as it advertises."""
        needle = name_substring.lower()
        svc_lower = SERVICE_UUID.lower()
        addr_lower = address.lower() if address else None

        def _matches(dev: BLEDevice, adv: Any) -> bool:
            extracted_mac = extract_mac_from_manufacturer_data(
                getattr(adv, "manufacturer_data", None)
            )
            if addr_lower is not None:
                matched = (dev.address or "").lower() == addr_lower or (
                    extracted_mac is not None and extracted_mac.lower() == addr_lower
                )
            else:
                uuids = [u.lower() for u in (getattr(adv, "service_uuids", None) or [])]
                if svc_lower in uuids:
                    matched = True
                else:
                    name = (dev.name or getattr(adv, "local_name", None) or "").lower()
                    matched = bool(needle and needle in name)

            if matched and dev.address:
                addr_key = dev.address.lower()
                if extracted_mac is not None:
                    _DISCOVERED_MACS[addr_key] = extracted_mac
                    _LOGGER.debug(
                        "Auto-extracted real MAC %s for %s from BLE manufacturer data",
                        extracted_mac,
                        dev.address,
                    )
                adv_rssi = getattr(adv, "rssi", None)
                if isinstance(adv_rssi, int):
                    _DISCOVERED_RSSIS[addr_key] = adv_rssi
            return matched

        return await BleakScanner.find_device_by_filter(_matches, timeout=timeout)

    async def connect(self, *, timeout: float = 10.0) -> None:
        """Connect, subscribe to notifications, run VSV3 handshake, and init."""
        if self.connected:
            return

        client = BleakClient(
            self._device_or_address,
            disconnected_callback=self._handle_disconnect,
            timeout=timeout,
        )
        try:
            await client.connect()
        except Exception as err:
            raise CosoriConnectionError(str(err)) from err

        self._client = client
        latest_rssi = discovered_rssi_for(self._device_or_address)
        if latest_rssi is not None:
            self.rssi = latest_rssi

        backend = getattr(client, "_backend", None)
        acquire_mtu = getattr(backend, "_acquire_mtu", None)
        if acquire_mtu is not None:
            try:
                await acquire_mtu()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not explicitly acquire BLE MTU", exc_info=True)
        _LOGGER.debug("BLE mtu_size=%s", getattr(client, "mtu_size", None))

        notify_char = client.services.get_characteristic(NOTIFY_UUID)
        write_char = client.services.get_characteristic(WRITE_UUID)
        if notify_char is None or write_char is None:
            await client.disconnect()
            self._client = None
            raise CosoriConnectionError(
                "Expected VSV3 FFF1/FFF2 characteristics not found"
            )

        self._write_char = write_char
        self._rx_buffer.clear()
        self._pending.clear()
        self._sequence = 0
        self._k1 = None
        self._session_iv = None
        self._ready = False

        try:
            await client.start_notify(notify_char, self._notification_handler)
            await asyncio.sleep(0.15)
            await self._handshake()
            self._ready = True
        except Exception:
            await self.disconnect()
            raise

        await self._post_connect_init()

    async def connect_with_retry(
        self,
        *,
        max_attempts: int = 0,
        retry_delay: float = 3.0,
        timeout: float = 10.0,
    ) -> None:
        """Retry connecting until successful (max_attempts=0 retries forever)."""
        attempt = 0
        while True:
            attempt += 1
            try:
                await self.connect(timeout=timeout)
                return
            except Exception as err:
                if max_attempts and attempt >= max_attempts:
                    raise
                _LOGGER.warning(
                    "Scale connect attempt %d failed (%s); retrying in %.1fs",
                    attempt,
                    err,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)

    async def disconnect(self) -> None:
        """Stop background tasks, clear ephemeral keys, and disconnect BLE."""
        self._stop_nutrition_task()
        self._active_profile = None
        self.active_preset_index = None

        client = self._client
        self._ready = False
        self._client = None
        self._write_char = None
        self._k1 = None
        self._session_iv = None
        self._cancel_pending()

        if client and client.is_connected:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("BLE disconnect failed", exc_info=True)

    async def send_nutrition_profile(
        self,
        calories_100g: float,
        carbs_100g: float,
        protein_100g: float,
        fat_100g: float,
        salt_100g: float,
        *,
        name: str = "Food",
        sodium_mg_100g: float | None = None,
        saturated_fat_100g: float = 0.0,
        trans_fat_100g: float = 0.0,
        fiber_100g: float = 0.0,
        sugars_100g: float = 0.0,
        cholesterol_mg_100g: float = 0.0,
        iron_mg_100g: float = 0.0,
    ) -> NutritionProfile:
        """Activate nutrition display mode and stream live macro updates."""
        if not self.connected:
            raise CosoriNotConnectedError("The scale is not connected")

        profile = NutritionProfile(
            name=name,
            calories_100g=calories_100g,
            carbs_100g=carbs_100g,
            protein_100g=protein_100g,
            fat_100g=fat_100g,
            salt_100g=salt_100g,
            sodium_mg_100g=sodium_mg_100g,
            saturated_fat_100g=saturated_fat_100g,
            trans_fat_100g=trans_fat_100g,
            fiber_100g=fiber_100g,
            sugars_100g=sugars_100g,
            cholesterol_mg_100g=cholesterol_mg_100g,
            iron_mg_100g=iron_mg_100g,
        )

        self.active_preset_index = None
        was_active = self._active_profile is not None
        self._active_profile = profile
        if not was_active:
            await self.request(
                CMD_SET_SAVE_STATE,
                b"\x01",
                response_optional=True,
                timeout=1.0,
                max_chunk_size=20,
                inter_chunk_delay=0.005,
            )
        await self._push_food_context(profile, self.latest_weight_g or 0.0)
        self._weight_changed_event.clear()
        self._ensure_nutrition_task()
        return profile

    async def clear_nutrition_profile(self) -> None:
        """Stop live nutrition display updates and exit foreground display mode."""
        self._active_profile = None
        self.active_preset_index = None
        self._stop_nutrition_task()
        if self.connected:
            try:
                await self.request(
                    CMD_SET_SAVE_STATE,
                    b"\x00",
                    response_optional=True,
                    timeout=2.0,
                )
            except CosoriScaleError:
                _LOGGER.debug("Failed sending 0x444C=0x00 clear state", exc_info=True)

    async def request(
        self,
        command: int,
        payload: bytes = b"",
        *,
        key_type: int = 1,
        timeout: float = 6.0,
        response_optional: bool = False,
        flags: int = FLAGS_REQUEST,
        max_chunk_size: int | None = None,
        inter_chunk_delay: float = 0.0,
    ) -> bytes:
        """Send a serialized VSV3 request and await its matching response."""
        if not self._ble_connected or self._write_char is None:
            raise CosoriNotConnectedError("The scale is not connected")

        async with self._command_lock:
            seq = self._next_sequence()
            frame = self._build_outbound_frame(
                command=command,
                sequence=seq,
                payload=payload,
                key_type=key_type,
                flags=flags,
            )
            loop = asyncio.get_running_loop()
            future: asyncio.Future[bytes] = loop.create_future()
            key = (command, seq)
            self._pending[key] = future

            try:
                await self._write_frame(
                    frame,
                    max_chunk_size=max_chunk_size,
                    inter_chunk_delay=inter_chunk_delay,
                )
                try:
                    return await asyncio.wait_for(future, timeout=timeout)
                except TimeoutError as err:
                    if response_optional:
                        return b""
                    raise CosoriTimeoutError(
                        f"Timed out waiting for response to 0x{command:04X}"
                    ) from err
            finally:
                self._pending.pop(key, None)

    async def send_frame(
        self,
        command: int,
        payload: bytes = b"",
        *,
        key_type: int = 1,
        flags: int = FLAGS_PUSH,
        max_chunk_size: int | None = None,
        inter_chunk_delay: float = 0.0,
    ) -> None:
        """Send a VSV3 frame without waiting for a response."""
        if not self._ble_connected or self._write_char is None:
            raise CosoriNotConnectedError("The scale is not connected")

        async with self._command_lock:
            seq = self._next_sequence()
            frame = self._build_outbound_frame(
                command=command,
                sequence=seq,
                payload=payload,
                key_type=key_type,
                flags=flags,
            )
            await self._write_frame(
                frame,
                max_chunk_size=max_chunk_size,
                inter_chunk_delay=inter_chunk_delay,
            )

    async def _send_push(
        self,
        command: int,
        payload: bytes = b"",
        *,
        key_type: int = 1,
        flags: int = FLAGS_PUSH,
        max_chunk_size: int | None = 20,
        inter_chunk_delay: float = 0.0,
    ) -> None:
        """Send a serialized fire-and-forget VSV3 push frame without waiting for ACK."""
        if not self._ble_connected or self._write_char is None:
            raise CosoriNotConnectedError("The scale is not connected")

        async with self._command_lock:
            seq = self._next_sequence()
            frame = self._build_outbound_frame(
                command=command,
                sequence=seq,
                payload=payload,
                key_type=key_type,
                flags=flags,
            )
            await self._write_frame(
                frame,
                max_chunk_size=max_chunk_size,
                inter_chunk_delay=inter_chunk_delay,
            )

    # ------------------------------------------------------------------
    # Internal Protocol & Handshake
    # ------------------------------------------------------------------
    async def _handshake(self) -> None:
        rng = secrets.SystemRandom()
        prime = random_prime()
        base = rng.randint(10, 100)
        private = rng.randint(5, 20)
        public = pow(base, private, prime)

        key_payload = build_key_negotiation_payload(
            self._mac_reversed,
            prime,
            base,
            public,
        )
        response = b""
        for attempt in range(1, 4):
            try:
                response = await self.request(
                    CMD_KEY_NEGOTIATION,
                    key_payload,
                    key_type=0,
                    timeout=2.5,
                    max_chunk_size=20,
                    inter_chunk_delay=0.005,
                )
                break
            except CosoriTimeoutError:
                if attempt >= 3:
                    raise
                _LOGGER.debug(
                    "0x4201 attempt %d timed out; retrying handshake frame", attempt
                )
                await asyncio.sleep(0.2)
        if len(response) < 4 or response[0] != 0:
            raise CosoriProtocolError(f"VSV3 0x4201 failed: {response.hex()}")

        mac_len = response[1]
        if len(response) < 2 + mac_len + 2:
            raise CosoriProtocolError("Malformed VSV3 0x4201 response")

        resp_mac = response[2 : 2 + mac_len]
        if resp_mac != self._mac_reversed:
            raise CosoriProtocolError(
                f"VSV3 0x4201 MAC mismatch: got {resp_mac.hex()}, "
                f"expected {self._mac_reversed.hex()}"
            )

        device_public = int.from_bytes(response[2 + mac_len : 4 + mac_len], "little")
        shared = pow(device_public, private, prime)
        self._k1 = derive_k1(shared, self._mac_reversed)

        self._session_iv = os.urandom(16)
        bind_payload = build_bind_payload(self._mac_reversed, self._session_iv)
        bind_response = b""
        for attempt in range(1, 3):
            try:
                bind_response = await self.request(
                    CMD_BIND,
                    bind_payload,
                    key_type=1,
                    timeout=3.0,
                    max_chunk_size=20,
                    inter_chunk_delay=0.005,
                )
                break
            except CosoriTimeoutError:
                if attempt >= 2:
                    raise
                _LOGGER.debug("0x4202 attempt %d timed out; retrying bind frame", attempt)
                await asyncio.sleep(0.2)
        if not bind_response or bind_response[0] != 0:
            raise CosoriProtocolError(f"VSV3 0x4202 bind failed: {bind_response.hex()}")

        if self.rssi is not None:
            _LOGGER.info(
                "VSV3 handshake complete for %s (RSSI: %d dBm)",
                self._mac_address,
                self.rssi,
            )
        else:
            _LOGGER.info("VSV3 handshake complete for %s", self._mac_address)

    async def _post_connect_init(self) -> None:
        # 1. Query initial status (weight, unit, stable)
        try:
            status = await self.request(CMD_QUERY_STATUS, timeout=1.5)
            if len(status) >= 7:
                self._apply_measurement(parse_measurement(status[:7]))
        except CosoriScaleError:
            _LOGGER.debug("Initial 0xA188 status query failed", exc_info=True)

        # 2. Sync timestamp + timezone (triggers live 0xA187 streaming)
        try:
            epoch = int(time.time()) & 0xFFFFFFFF
            ts_payload = epoch.to_bytes(4, "little") + bytes([_local_tz_byte()])
            await self.request(
                CMD_SET_TIME,
                ts_payload,
                response_optional=True,
                timeout=1.5,
                max_chunk_size=20,
                inter_chunk_delay=0.005,
            )
        except CosoriScaleError:
            _LOGGER.debug("0xA081 time sync failed", exc_info=True)

        # 3. Query battery level
        try:
            bat = await self.request(CMD_QUERY_BATTERY, timeout=1.5)
            if bat:
                self.battery_percent = bat[0]
        except CosoriScaleError:
            _LOGGER.debug("0xA100 battery query failed", exc_info=True)

        # 4. Query built-in / saved scale presets
        try:
            await self.query_presets()
        except CosoriScaleError as err:
            _LOGGER.warning("0x4443 preset query failed: %s", err)

        # 5. Query offline weighing history
        try:
            await self.query_offline_history(since_epoch=0)
        except CosoriScaleError as err:
            _LOGGER.warning("0x4446 offline history query failed: %s", err)

    async def query_presets(self) -> list[ScalePreset]:
        """Fetch all pages of built-in/saved quick-food presets from the scale."""
        all_presets: list[ScalePreset] = []
        page = 1
        total_pages = 1
        while page <= total_pages and page <= 20:
            resp = await self.request(
                CMD_QUERY_PRESETS,
                bytes([page]),
                timeout=3.0,
                max_chunk_size=20,
                inter_chunk_delay=0.005,
            )
            if not resp:
                break
            cur_page, resp_total, items = parse_presets_page(resp)
            all_presets.extend(items)
            total_pages = max(resp_total, cur_page)
            page += 1
        self.presets = all_presets
        _LOGGER.info("Loaded %d built-in scale presets", len(all_presets))
        return all_presets

    async def query_offline_history_raw(
        self,
        *,
        since_epoch: int = 0,
        max_pages: int = 20,
    ) -> list[bytes]:
        """Fetch raw CMD_QUERY_OFFLINE_HISTORY (0x4446) response pages."""
        if not self.connected:
            raise CosoriNotConnectedError("The scale is not connected")

        pages: list[bytes] = []
        page = 1
        total_pages = 1
        while page <= total_pages and page <= max_pages:
            resp = await self.request(
                CMD_QUERY_OFFLINE_HISTORY,
                encode_offline_history_request(page, since_epoch),
                timeout=3.0,
                max_chunk_size=20,
                inter_chunk_delay=0.005,
            )
            if not resp:
                break
            pages.append(resp)
            if len(resp) >= 2:
                cur_page, resp_total = resp[0], resp[1]
                total_pages = max(resp_total, cur_page)
            page += 1
        return pages

    async def query_offline_history(
        self,
        *,
        since_epoch: int = 0,
        max_pages: int = 20,
    ) -> list[OfflineHistoryRecord]:
        """Fetch and decode CMD_QUERY_OFFLINE_HISTORY (0x4446) records from the scale."""
        raw_pages = await self.query_offline_history_raw(
            since_epoch=since_epoch,
            max_pages=max_pages,
        )
        records: list[OfflineHistoryRecord] = []
        for raw in raw_pages:
            _, _, items = parse_offline_history_page(raw)
            records.extend(items)
        self.offline_history = records
        if records:
            _LOGGER.info("Loaded %d offline history records from scale", len(records))
        else:
            _LOGGER.debug("No offline history records on scale")
        return records

    async def set_presets(
        self,
        presets: Sequence[ScalePreset],
        *,
        max_per_page: int = 6,
    ) -> list[ScalePreset]:
        """Write quick-food presets to the scale via CMD_SET_PRESETS (0x4440).

        Renumbers slots sequentially `1..N`, chunks writes to 20 bytes (matching
        VeSync's captured 0x4440 transfer), updates `self.presets`, and returns
        the saved preset list.
        """
        if not self.connected:
            raise CosoriNotConnectedError("The scale is not connected")

        if max_per_page < 1:
            raise ValueError("max_per_page must be >= 1")

        normalized = [
            ScalePreset(
                slot_id=idx,
                name=p.name,
                reference_weight_g=p.reference_weight_g,
                nutrition=p.nutrition,
            )
            for idx, p in enumerate(presets, start=1)
        ]

        if not normalized:
            pages: list[list[ScalePreset]] = [[]]
        else:
            pages = [
                normalized[i : i + max_per_page]
                for i in range(0, len(normalized), max_per_page)
            ]

        total_pages = len(pages)
        for page_num, chunk in enumerate(pages, start=1):
            payload = encode_presets_page(chunk, page=page_num, total_pages=total_pages)
            await self.request(
                CMD_SET_PRESETS,
                payload,
                timeout=5.0,
                max_chunk_size=20,
                inter_chunk_delay=0.005,
            )

        self.presets = normalized
        self.active_preset_index = None
        _LOGGER.info("Saved %d presets to Cosori scale", len(normalized))
        return normalized

    async def set_standby_seconds(self, seconds: int) -> int:
        """Configure the scale's auto-sleep timeout via CMD_SET_STANDBY (0xA104)."""
        if not self.connected:
            raise CosoriNotConnectedError("The scale is not connected")
        payload = encode_standby_seconds(seconds)
        await self.request(
            CMD_SET_STANDBY,
            payload,
            timeout=2.0,
            max_chunk_size=20,
            inter_chunk_delay=0.005,
        )
        self.standby_seconds = int(seconds)
        _LOGGER.info("Set Cosori standby timeout to %ds", self.standby_seconds)
        return self.standby_seconds

    async def set_unit_config(self, unit_mask: int = ALL_UNITS_MASK) -> int:
        """Configure enabled scale display units via CMD_SET_UNIT_CONFIG (0x4102)."""
        if not self.connected:
            raise CosoriNotConnectedError("The scale is not connected")
        payload = encode_unit_config(unit_mask)
        await self.request(
            CMD_SET_UNIT_CONFIG,
            payload,
            timeout=2.0,
            max_chunk_size=20,
            inter_chunk_delay=0.005,
        )
        _LOGGER.info("Set Cosori unit bitmask to 0x%04X", int(unit_mask))
        return int(unit_mask)

    async def set_unit(self, unit: str) -> str:
        """Switch the scale's active display unit via CMD_UNIT_REPORT (0xA182)."""
        if not self.connected:
            raise CosoriNotConnectedError("The scale is not connected")
        canonical, payload = encode_unit_code(unit)
        await self.request(
            CMD_UNIT_REPORT,
            payload,
            response_optional=True,
            timeout=1.5,
            max_chunk_size=20,
            inter_chunk_delay=0.005,
        )
        self.latest_unit = canonical
        _LOGGER.info("Switched Cosori display unit to %s", canonical)
        return canonical

    def _build_outbound_frame(
        self,
        *,
        command: int,
        sequence: int,
        payload: bytes,
        key_type: int,
        flags: int,
    ) -> bytes:
        encrypted = self._encrypt_payload(command, payload, key_type)
        return build_frame(
            command=command,
            sequence=sequence,
            payload=encrypted,
            key_type=key_type,
            flags=flags,
        )

    def _encrypt_payload(self, command: int, payload: bytes, key_type: int) -> bytes:
        if key_type == 0 or not payload:
            return payload
        if key_type != 1:
            raise CosoriProtocolError(f"Unsupported outbound key type K{key_type}")
        if self._k1 is None:
            raise CosoriProtocolError("VSV3 K1 key is not established")
        iv = _ZERO_IV if command == CMD_BIND else self._session_iv
        if iv is None:
            raise CosoriProtocolError("VSV3 session IV is not established")
        return aes_encrypt(self._k1, iv, payload)

    def _decrypt_payload(self, payload: bytes, key_type: int) -> bytes:
        if key_type == 0 or not payload:
            return payload
        if key_type != 1:
            raise CosoriProtocolError(f"Unsupported inbound key type K{key_type}")
        if self._k1 is None or self._session_iv is None:
            raise CosoriProtocolError("VSV3 session keys are not established")
        return aes_decrypt(self._k1, self._session_iv, payload)

    def _next_sequence(self) -> int:
        seq = self._sequence & 0xFF
        self._sequence = (self._sequence + 1) & 0xFF
        return seq

    async def _write_frame(
        self,
        frame: bytes,
        *,
        max_chunk_size: int | None = None,
        inter_chunk_delay: float = 0.0,
    ) -> None:
        if self._client is None or self._write_char is None:
            raise CosoriNotConnectedError("The scale is not connected")

        sizes: list[int] = []
        try:
            char_max = int(self._write_char.max_write_without_response_size)
            if char_max > 0:
                sizes.append(char_max)
        except Exception:  # noqa: BLE001
            pass

        mtu = int(getattr(self._client, "mtu_size", 0) or 0)
        if mtu >= 23:
            sizes.append(mtu - 3)

        chunk_size = min(min(sizes), 244) if sizes else 20
        if max_chunk_size is not None and max_chunk_size > 0:
            chunk_size = min(chunk_size, max_chunk_size)
        if chunk_size < 20:
            chunk_size = 20

        try:
            for offset in range(0, len(frame), chunk_size):
                await self._client.write_gatt_char(
                    self._write_char,
                    frame[offset : offset + chunk_size],
                    response=False,
                )
                if inter_chunk_delay > 0 and (offset + chunk_size) < len(frame):
                    await asyncio.sleep(inter_chunk_delay)
                else:
                    await asyncio.sleep(0)
        except Exception as err:
            raise CosoriConnectionError(str(err)) from err

    def _notification_handler(self, _sender: Any, data: bytearray) -> None:
        self._rx_buffer.extend(bytes(data))
        for raw in pop_frames(self._rx_buffer):
            try:
                self._handle_frame(raw)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Failed to process VSV3 frame", exc_info=True)

    def _handle_frame(self, raw: bytes) -> None:
        decoded = decode_frame(raw)
        if not checksum_ok(raw):
            raise CosoriProtocolError("Invalid VSV3 checksum")

        payload = self._decrypt_payload(decoded.payload, decoded.key_type)

        if decoded.is_response:
            future = self._pending.get((decoded.command, decoded.sequence))
            if future is not None and not future.done():
                future.set_result(payload)
            return

        if decoded.command == CMD_LIVE_MEASUREMENT:
            meas = parse_measurement(payload)
            self._apply_measurement(meas)
            if self._active_profile is not None:
                self._weight_changed_event.set()
            if self._on_weight is not None:
                self._dispatch_callback(self._on_weight, meas)
        elif decoded.command == CMD_BUTTON_REPORT:
            _LOGGER.debug("Button report 0x444A: %s", payload.hex())
            event = parse_button_event(payload)
            if (event.left or event.right) and self._active_profile is None and self.presets:
                n = len(self.presets)
                if event.right:
                    self.active_preset_index = (
                        0
                        if self.active_preset_index is None
                        else (self.active_preset_index + 1) % n
                    )
                elif event.left:
                    self.active_preset_index = (
                        n - 1
                        if self.active_preset_index is None
                        else (self.active_preset_index - 1) % n
                    )
                preset = self.presets[self.active_preset_index]
                _LOGGER.info("Scale preset selected: [%d] %s", preset.slot_id, preset.name)
                if self._on_preset_select is not None:
                    self._dispatch_callback(self._on_preset_select, preset)
            if event.tick:
                final_weight_g = (
                    self.latest_weight_g if self.latest_weight_g is not None else 0.0
                )
                _LOGGER.info("Tick button pressed (final weight: %.1fg)", final_weight_g)
                if self._active_profile is not None:
                    self._spawn_bg(self.clear_nutrition_profile())
                if self._on_tick_confirm is not None:
                    self._dispatch_callback(self._on_tick_confirm, final_weight_g)
                self.active_preset_index = None
        elif decoded.command == CMD_UNIT_REPORT and len(payload) >= 2:
            code = int.from_bytes(payload[:2], "little")
            # 0xA182 reports unit in wire order matching UNIT_PAYLOADS (swap byte order)
            unit_key = int.from_bytes(bytes([payload[1], payload[0]]), "little")
            unit = WEIGHT_UNIT_CODES.get(unit_key) or WEIGHT_UNIT_CODES.get(code)
            if unit is not None:
                self.latest_unit = unit
        elif decoded.command == CMD_WAKE_EVENT:
            _LOGGER.debug("Scale wake/load event 0xA178: %s", payload.hex())
        else:
            _LOGGER.info(
                "Unhandled inbound VSV3 frame cmd=0x%04X flags=0x%02X payload=%s",
                decoded.command,
                decoded.flags,
                payload.hex(),
            )

    def _apply_measurement(self, meas: Measurement) -> None:
        self.latest_weight_g = meas.weight_g
        self.is_stable = meas.stable
        self.latest_unit = meas.unit
        self.last_updated = dt.datetime.now(dt.timezone.utc)

    # ------------------------------------------------------------------
    # Coalesced Nutrition Display Updater
    # ------------------------------------------------------------------
    async def _push_food_context(
        self,
        profile: NutritionProfile,
        weight_g: float,
    ) -> None:
        scaled = profile.scaled_for_weight(weight_g)
        payload = encode_food_context(profile.name, scaled)
        await self._send_push(
            CMD_SET_FOOD_CONTEXT,
            payload,
            key_type=1,
            flags=FLAGS_PUSH,
            max_chunk_size=20,
            inter_chunk_delay=0.0,
        )
        self._last_push_monotonic = time.monotonic()

    def _ensure_nutrition_task(self) -> None:
        if self._nutrition_task is None or self._nutrition_task.done():
            self._weight_changed_event.clear()
            self._nutrition_task = asyncio.create_task(self._nutrition_push_loop())

    def _stop_nutrition_task(self) -> None:
        if self._nutrition_task is not None and not self._nutrition_task.done():
            self._nutrition_task.cancel()
        self._nutrition_task = None

    async def _nutrition_push_loop(self) -> None:
        try:
            while self._active_profile is not None and self.connected:
                try:
                    await asyncio.wait_for(
                        self._weight_changed_event.wait(),
                        timeout=self._keepalive_interval,
                    )
                    self._weight_changed_event.clear()
                except TimeoutError:
                    pass

                # Floor push cadence so rapid weight jitter doesn't flood BlueZ
                # faster than VeSync's ~84ms stream interval.
                elapsed = time.monotonic() - self._last_push_monotonic
                if elapsed < self._min_push_interval:
                    await asyncio.sleep(self._min_push_interval - elapsed)

                profile = self._active_profile
                if profile is None or not self.connected:
                    break
                try:
                    await self._push_food_context(profile, self.latest_weight_g or 0.0)
                except CosoriScaleError as err:
                    now = time.monotonic()
                    if (now - self._last_push_warn_monotonic) >= 5.0:
                        self._last_push_warn_monotonic = now
                        _LOGGER.warning("Nutrition display push failed: %s", err)
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Disconnect & Callback Helpers
    # ------------------------------------------------------------------
    def _dispatch_callback(self, callback: Callable[..., Any], *args: Any) -> None:
        result = callback(*args)
        if inspect.isawaitable(result):
            self._spawn_bg(result)  # type: ignore[arg-type]

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                _LOGGER.error("Unhandled exception in background scale task", exc_info=exc)

        task.add_done_callback(_on_done)

    def _cancel_pending(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()

    def _handle_disconnect(self, client: BleakClient) -> None:
        if client is not self._client:
            _LOGGER.debug("Ignoring stale/pre-connect BLE disconnect callback")
            return
        self._stop_nutrition_task()
        self._ready = False
        self.active_preset_index = None
        self._client = None
        self._write_char = None
        self._k1 = None
        self._session_iv = None
        self._cancel_pending()
        if self._on_disconnect is not None:
            self._dispatch_callback(self._on_disconnect)
