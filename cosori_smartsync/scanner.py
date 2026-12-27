"""Optional Linux `evdev` HID barcode scanner reader.

Supports USB and 2.4GHz/Bluetooth HID barcode scanners running in keyboard
wedge mode on headless Linux (Docker, Raspberry Pi, Home Assistant OS, LXC)
without requiring a TTY or focused terminal window.

The keycode decoder (`decode_evdev_key` and `BarcodeBuffer`) uses only pure
Python and Linux `input-event-codes.h` constants so it is 100% unit-testable
on macOS without installing `evdev`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import inspect
import logging
import os
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Linux input event constants (from linux/input-event-codes.h)
EV_KEY = 1
KEY_ENTER = 28
KEY_KPENTER = 96
KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54
KEY_DOWN = 1

_UNSHIFTED_KEYS: dict[int, str] = {
    # Number row
    2: "1",
    3: "2",
    4: "3",
    5: "4",
    6: "5",
    7: "6",
    8: "7",
    9: "8",
    10: "9",
    11: "0",
    12: "-",
    # Top letter row
    16: "q",
    17: "w",
    18: "e",
    19: "r",
    20: "t",
    21: "y",
    22: "u",
    23: "i",
    24: "o",
    25: "p",
    # Home letter row
    30: "a",
    31: "s",
    32: "d",
    33: "f",
    34: "g",
    35: "h",
    36: "j",
    37: "k",
    38: "l",
    # Bottom letter row
    44: "z",
    45: "x",
    46: "c",
    47: "v",
    48: "b",
    49: "n",
    50: "m",
    # Punctuation / whitespace
    52: ".",
    53: "/",
    57: " ",
    # Numpad digits & slash/dot/minus
    71: "7",
    72: "8",
    73: "9",
    74: "-",
    75: "4",
    76: "5",
    77: "6",
    79: "1",
    80: "2",
    81: "3",
    82: "0",
    83: ".",
    98: "/",
}

_SHIFTED_PUNCTUATION: dict[int, str] = {
    12: "_",
}

_DIGIT_KEY_CODES = frozenset({2, 3, 4, 5, 6, 7, 8, 9, 10, 11})
_SCANNER_NAME_RE = re.compile(
    r"barcode|scanner|hid|reader|symbol|honeywell|zebra|netum|tera|eyoyo|inateck",
    re.IGNORECASE,
)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def decode_evdev_key(code: int, shifted: bool = False) -> str | None:
    """Decode a Linux `evdev` key code into a barcode character, or None."""
    if shifted and code in _SHIFTED_PUNCTUATION:
        return _SHIFTED_PUNCTUATION[code]
    ch = _UNSHIFTED_KEYS.get(code)
    if ch is None:
        return None
    if shifted and ch.isalpha():
        return ch.upper()
    return ch


class BarcodeBuffer:
    """Accumulates `EV_KEY` events into complete barcodes terminated by Enter."""

    def __init__(self) -> None:
        self._chars: list[str] = []
        self._left_shift = False
        self._right_shift = False

    @property
    def shifted(self) -> bool:
        return self._left_shift or self._right_shift

    def reset(self) -> None:
        self._chars.clear()
        self._left_shift = False
        self._right_shift = False

    def feed(self, code: int, value: int) -> str | None:
        """Process a single `EV_KEY` event (`value`: 0=up, 1=down, 2=repeat).

        Returns the stripped barcode string when Enter is pressed with a
        non-empty buffer; otherwise returns `None`.
        """
        if code == KEY_LEFTSHIFT:
            self._left_shift = value != 0
            return None
        if code == KEY_RIGHTSHIFT:
            self._right_shift = value != 0
            return None

        if value != KEY_DOWN:
            return None

        if code in (KEY_ENTER, KEY_KPENTER):
            barcode = "".join(self._chars).strip()
            self._chars.clear()
            return barcode or None

        ch = decode_evdev_key(code, shifted=self.shifted)
        if ch is not None:
            self._chars.append(ch)
        return None


@dataclass(slots=True)
class ScannerConfig:
    """Configuration for the optional Linux `evdev` HID barcode scanner."""

    device: str = ""
    grab: bool = True
    reconnect_delay_seconds: float = 3.0

    @property
    def enabled(self) -> bool:
        return bool(self.device)

    @classmethod
    def from_env(cls) -> ScannerConfig:
        return cls(
            device=os.environ.get("SCANNER_DEVICE", "").strip(),
            grab=_parse_bool(os.environ.get("SCANNER_GRAB"), True),
            reconnect_delay_seconds=float(os.environ.get("SCANNER_RECONNECT_DELAY", "3.0")),
        )


BarcodeHandler = Callable[[str], Awaitable[Any] | Any]


def _pick_evdev_device(evdev_mod: Any, configured: str) -> Any | None:
    """Open the configured `/dev/input/...` path or auto-discover a scanner."""
    if configured.lower() != "auto":
        return evdev_mod.InputDevice(configured)

    candidates: list[tuple[int, Any]] = []
    for path in evdev_mod.list_devices():
        try:
            dev = evdev_mod.InputDevice(path)
        except OSError:
            continue

        caps = dev.capabilities().get(EV_KEY, [])
        key_set = set(caps)
        if not (_DIGIT_KEY_CODES.issubset(key_set) and KEY_ENTER in key_set):
            dev.close()
            continue

        priority = 0 if _SCANNER_NAME_RE.search(dev.name or "") else 1
        candidates.append((priority, dev))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1].path))
    chosen = candidates[0][1]
    for _, other in candidates[1:]:
        other.close()
    return chosen


class EvdevScanner:
    """Async background reader for a Linux `evdev` HID barcode scanner."""

    def __init__(
        self,
        config: ScannerConfig,
        *,
        on_barcode: BarcodeHandler | None = None,
    ) -> None:
        self.config = config
        self._on_barcode = on_barcode
        self.connected = False
        self.device_path: str | None = None
        self.device_name: str | None = None

        self._running = False
        self._task: asyncio.Task[Any] | None = None

    def set_handler(self, on_barcode: BarcodeHandler) -> None:
        self._on_barcode = on_barcode

    async def start(self) -> None:
        if not self.config.enabled or self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self.connected = False

    async def _emit_barcode(self, barcode: str) -> None:
        if self._on_barcode is None:
            return
        try:
            result = self._on_barcode(barcode)
            if inspect.isawaitable(result):
                await result
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Scanner handler failed for %s: %s", barcode, err)

    async def _run_loop(self) -> None:
        try:
            import evdev  # type: ignore[import-not-found]
        except ImportError:
            _LOGGER.warning(
                "SCANNER_DEVICE=%r is set, but 'evdev' is not available on this platform; "
                "disabling HID scanner listener.",
                self.config.device,
            )
            self._running = False
            return

        _LOGGER.info(
            "Starting evdev barcode scanner listener (device=%s, grab=%s)",
            self.config.device,
            self.config.grab,
        )

        while self._running:
            device: Any | None = None
            grabbed = False
            buf = BarcodeBuffer()
            try:
                device = _pick_evdev_device(evdev, self.config.device)
                if device is None:
                    _LOGGER.debug(
                        "No matching HID barcode scanner found yet; retrying in %.1fs",
                        self.config.reconnect_delay_seconds,
                    )
                    await asyncio.sleep(self.config.reconnect_delay_seconds)
                    continue

                if self.config.grab:
                    try:
                        device.grab()
                        grabbed = True
                    except OSError as err:
                        _LOGGER.warning(
                            "Could not exclusively grab %s (%s); continuing ungrabbed",
                            device.path,
                            err,
                        )

                self.connected = True
                self.device_path = device.path
                self.device_name = device.name
                _LOGGER.info(
                    "HID barcode scanner connected: %s (%s, grab=%s)",
                    device.name,
                    device.path,
                    grabbed,
                )

                async for event in device.async_read_loop():
                    if not self._running:
                        break
                    if event.type != EV_KEY:
                        continue
                    barcode = buf.feed(event.code, event.value)
                    if barcode is not None:
                        _LOGGER.debug("evdev scanned barcode: %s", barcode)
                        await self._emit_barcode(barcode)
            except asyncio.CancelledError:
                break
            except Exception as err:  # noqa: BLE001
                detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                _LOGGER.warning(
                    "HID barcode scanner error (%s); retrying in %.1fs",
                    detail,
                    self.config.reconnect_delay_seconds,
                )
                await asyncio.sleep(self.config.reconnect_delay_seconds)
            finally:
                self.connected = False
                if device is not None:
                    if grabbed:
                        try:
                            device.ungrab()
                        except OSError:
                            pass
                    try:
                        device.close()
                    except OSError:
                        pass
