#!/usr/bin/env python3
"""Quick CLI test to verify two-way communication with the Cosori nutrition scale.

Steps performed:
1. Scans for the scale (or connects directly to --address).
2. Completes the VSV3 Diffie-Hellman + AES-128-CBC handshake.
3. Pushes a test per-100g nutrition profile to the scale display.
4. Streams live weight updates and waits for you to press the physical tick button.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

_PKG_DIR = str(Path(__file__).resolve().parent / "cosori_smartsync")
if _PKG_DIR not in sys.path:
    sys.path.insert(0, _PKG_DIR)

from scale_client import (
    CosoriScaleClient,
    Measurement,
    discovered_mac_for,
    parse_offline_history_page,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify Cosori Smart Nutrition Scale BLE two-way control & tick confirm."
    )
    parser.add_argument(
        "--address",
        default=None,
        help="BLE address or macOS CoreBluetooth UUID (auto-scans if omitted).",
    )
    parser.add_argument(
        "--mac",
        default=None,
        help="Optional real 6-byte Bluetooth MAC override (auto-extracted from BLE ads when scanning).",
    )
    parser.add_argument(
        "--probe-history",
        action="store_true",
        help="Query raw 0x4446 offline history pages from the scale and exit.",
    )
    parser.add_argument(
        "--since-epoch",
        type=int,
        default=0,
        help="Unix timestamp filter for --probe-history (default: 0 = all).",
    )
    parser.add_argument(
        "--standby",
        type=int,
        default=None,
        help="Set scale auto-sleep timeout in seconds (30..1800) via 0xA104.",
    )
    parser.add_argument(
        "--unit",
        default=None,
        help="Switch scale display unit (g, oz, lb:oz, mL water, mL milk) via 0xA182.",
    )
    parser.add_argument("--name", default="Test Food", help="Food label shown on scale.")
    parser.add_argument("--calories", type=float, default=200.0, help="kcal per 100g.")
    parser.add_argument("--carbs", type=float, default=20.0, help="Carbs (g) per 100g.")
    parser.add_argument("--protein", type=float, default=15.0, help="Protein (g) per 100g.")
    parser.add_argument("--fat", type=float, default=5.0, help="Fat (g) per 100g.")
    parser.add_argument("--salt", type=float, default=1.0, help="Salt (g) per 100g.")
    parser.add_argument("--debug", action="store_true", help="Enable verbose logging.")
    return parser


async def run(args: argparse.Namespace) -> int:
    target: object
    if args.address:
        target = args.address
        resolved_mac = args.mac or os.environ.get("COSORI_MAC") or None
        print(f"Connecting to {args.address} (MAC={resolved_mac})...")
    else:
        print("Turn on your Cosori scale now. Scanning for up to 15s...")
        device = await CosoriScaleClient.discover(timeout=15.0)
        if device is None:
            print("No Cosori scale found. Make sure it is awake and not connected to VeSync.")
            return 1
        auto_mac = discovered_mac_for(device)
        print(f"Found: {device.name or 'Unknown'} ({device.address})")
        if auto_mac:
            print(f"Auto-extracted MAC from BLE advertisement: {auto_mac}")
        resolved_mac = args.mac or auto_mac or os.environ.get("COSORI_MAC") or None
        target = device

    confirmed_event = asyncio.Event()
    confirmed_weight: list[float] = []
    disconnected_event = asyncio.Event()
    last_printed: list[tuple[float, str, bool] | None] = [None]

    def on_weight(meas: Measurement) -> None:
        key = (round(meas.weight_g, 2), meas.unit, meas.stable)
        if key != last_printed[0]:
            last_printed[0] = key
            state = "STABLE" if meas.stable else "settling"
            print(f"  Weight: {meas.value:6.1f} {meas.unit:<11s} ({meas.weight_g:6.1f} g) [{state}]")

    def on_tick(final_weight_g: float) -> None:
        confirmed_weight.append(final_weight_g)
        confirmed_event.set()

    def on_disconnect() -> None:
        if not confirmed_event.is_set():
            print("\nScale disconnected before tick confirmation.")
        disconnected_event.set()

    client = CosoriScaleClient(
        target,  # type: ignore[arg-type]
        mac_address=resolved_mac,
        on_weight=on_weight,
        on_tick_confirm=on_tick,
        on_disconnect=on_disconnect,
    )

    try:
        await client.connect(timeout=12.0)
        bat = f"{client.battery_percent}%" if client.battery_percent is not None else "unknown"
        print(f"Connected! Handshake OK. Battery: {bat}")
        if client.presets:
            names = ", ".join(f"[{p.slot_id}] {p.name}" for p in client.presets)
            print(f"Scale presets ({len(client.presets)}): {names}")

        if args.standby is not None:
            applied = await client.set_standby_seconds(args.standby)
            print(f"Set standby auto-sleep timeout to {applied}s")
        if args.unit is not None:
            applied_unit = await client.set_unit(args.unit)
            print(f"Switched scale display unit to {applied_unit}")
        if (args.standby is not None or args.unit is not None) and not args.probe_history:
            await asyncio.sleep(0.2)
            return 0

        if args.probe_history:
            print(f"\nQuerying offline history (0x4446, since_epoch={args.since_epoch})...")
            pages = await client.query_offline_history_raw(since_epoch=args.since_epoch)
            if not pages:
                print("No response pages returned.")
                return 0
            for idx, page_bytes in enumerate(pages, start=1):
                ascii_view = "".join(chr(b) if 32 <= b <= 126 else "." for b in page_bytes)
                print(f"\nPage {idx} ({len(page_bytes)} bytes):")
                print(f"  HEX  : {page_bytes.hex()}")
                print(f"  ASCII: {ascii_view}")
                try:
                    _p, _tp, records = parse_offline_history_page(page_bytes)
                    for rec in records:
                        local_ts = rec.logged_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
                        nut = rec.nutrition
                        print(
                            f"  -> [#{rec.record_id}] {local_ts} | {rec.name} | "
                            f"{rec.value:.1f} {rec.unit} ({rec.weight_g:.1f}g) | "
                            f"{nut.calories_kcal:.1f} kcal, {nut.total_carbs_g:.1f}g c, "
                            f"{nut.protein_g:.1f}g p, {nut.total_fat_g:.1f}g f, "
                            f"{nut.sodium_mg / 400.0:.2f}g salt"
                        )
                except Exception as err:  # noqa: BLE001
                    print(f"  (Could not decode records: {err})")
            if all(len(p) == 2 and p == b"\x01\x01" for p in pages):
                print("\nHistory is empty (0101). To capture a real record:")
                print("  1. Stop any connected bridge/HA add-on and wake the scale.")
                print("  2. Cycle to a preset with < / >, place a known weight on it, and press TICK.")
                print("  3. Wait ~2s, then re-run: .venv/bin/python test_hardware.py --probe-history")
            return 0

        profile = await client.send_nutrition_profile(
            calories_100g=args.calories,
            carbs_100g=args.carbs,
            protein_100g=args.protein,
            fat_100g=args.fat,
            salt_100g=args.salt,
            name=args.name,
        )
        print(
            f"\nPushed '{profile.name}' per 100g: "
            f"{profile.calories_100g:.1f} kcal | "
            f"{profile.carbs_100g:.1f}g carbs | "
            f"{profile.protein_100g:.1f}g protein | "
            f"{profile.fat_100g:.1f}g fat | "
            f"{profile.salt_100g:.2f}g salt ({profile.effective_sodium_mg_100g:.0f}mg sodium)"
        )
        print("Place a weight on the scale to check the live screen update, then press the TICK button...\n")

        wait_tick = asyncio.create_task(confirmed_event.wait())
        wait_disc = asyncio.create_task(disconnected_event.wait())
        done, pending = await asyncio.wait(
            {wait_tick, wait_disc},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()

        if wait_tick in done:
            final_g = confirmed_weight[0]
            scaled = profile.scaled_for_weight(final_g)
            print("\n=== TICK BUTTON CONFIRMED ===")
            print(f"Final weight : {final_g:.1f} g")
            print(f"Calories     : {scaled.calories_kcal:.1f} kcal")
            print(f"Carbs        : {scaled.total_carbs_g:.1f} g")
            print(f"Protein      : {scaled.protein_g:.1f} g")
            print(f"Fat          : {scaled.total_fat_g:.1f} g")
            print(f"Sodium       : {scaled.sodium_mg:.1f} mg (salt {scaled.sodium_mg / 400.0:.2f} g)")
            # Brief moment for clear_nutrition_profile (0x444C=0x00) to flush
            await asyncio.sleep(0.3)
            return 0

        return 1
    finally:
        await client.disconnect()


def main() -> None:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        exit_code = asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nAborted by user.")
        exit_code = 130
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
