"""Multi-user family profiles and local SVG Code 128B barcode card renderer.

Allows multiple household members to share one Cosori Smart Nutrition Scale,
each logging to their own SparkyFitness account via a separate API key kept
strictly server-side. Printed stickers carry only harmless identifiers such as
``PROFILE:alice`` — raw SparkyFitness API keys are never rendered or exposed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import html
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)

_PROFILE_PREFIXES: tuple[str, ...] = (
    "cosori-profile:",
    "sf-profile:",
    "profile:",
)

# Standard ISO/IEC 15417 Code 128 bar/space module widths (values 0..106).
# Each entry is 6 digits (3 bar + 3 space widths summing to 11), except Stop (106)
# which has 7 digits summing to 13.
_CODE128_PATTERNS: tuple[str, ...] = (
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312",
    "132212", "221213", "221312", "231212", "112232", "122132", "122231", "113222",
    "123122", "123221", "223211", "221132", "221231", "213212", "223112", "312131",
    "311222", "321122", "321221", "312212", "322112", "322211", "212123", "212321",
    "232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
    "231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121",
    "313121", "211331", "231131", "213113", "213311", "213131", "311123", "311321",
    "331121", "312113", "312311", "332111", "314111", "221411", "431111", "111224",
    "111422", "121124", "121421", "141122", "141221", "112214", "112412", "122114",
    "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
    "111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112",
    "421211", "212141", "214121", "412121", "111143", "111341", "131141", "114113",
    "114311", "411113", "411311", "113141", "114131", "311141", "411131", "211412",
    "211214", "211232", "2331112",
)
_CODE128_START_B = 104
_CODE128_STOP = 106


@dataclass(frozen=True, slots=True)
class UserProfile:
    """Household user profile backed by a dedicated SparkyFitness API key."""

    id: str
    name: str
    sparky_token: str
    sparky_url: str | None = None
    default_meal_type: str | None = None
    entry_note: str | None = None
    code: str = ""

    @property
    def effective_code(self) -> str:
        """Barcode / QR payload identifying this profile (never contains API keys)."""
        return self.code.strip() or f"PROFILE:{self.id}"

    def summary(self) -> dict[str, Any]:
        """Public JSON-serializable summary with secrets strictly omitted."""
        return {
            "id": self.id,
            "name": self.name,
            "code": self.effective_code,
            "default_meal_type": self.default_meal_type,
            "entry_note": self.entry_note,
        }


def slugify_profile_id(name: str) -> str:
    """Normalize a display name into a short URL/barcode-safe profile ID."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", (name or "").strip().lower()).strip("-_")
    return cleaned or "user"


def _read_raw_profiles_from_env() -> list[Mapping[str, Any]]:
    raw_json = os.environ.get("PROFILES_JSON", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, Mapping)]
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Invalid PROFILES_JSON (%s); ignoring", err)
        return []

    file_path = os.environ.get("PROFILES_FILE", "").strip()
    if file_path:
        path = Path(file_path)
        if not path.exists():
            _LOGGER.warning("PROFILES_FILE %s not found; ignoring", path)
            return []
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, Mapping)]
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not parse PROFILES_FILE %s (%s); ignoring", path, err)
    return []


def load_profiles(
    raw_profiles: Sequence[Mapping[str, Any]] | None = None,
    *,
    default_token: str = "",
    default_url: str = "",
) -> list[UserProfile]:
    """Load configured household profiles.

    Returns ``[]`` when no extra profiles are configured so single-user mode
    remains completely unchanged. When at least one profile is configured and
    ``default_token`` is not already represented, prepends a default profile so
    users can always switch back cleanly.
    """
    entries = list(raw_profiles) if raw_profiles is not None else _read_raw_profiles_from_env()
    if not entries:
        return []

    profiles: list[UserProfile] = []
    used_ids: set[str] = set()
    for item in entries:
        name = str(item.get("name") or "").strip()
        token = str(item.get("sparky_token") or item.get("token") or "").strip()
        if not name or not token:
            _LOGGER.warning("Skipping profile entry missing name or sparky_token: %r", name)
            continue

        base_id = slugify_profile_id(str(item.get("id") or name))
        pid = base_id
        suffix = 2
        while pid in used_ids:
            pid = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(pid)

        url = str(item.get("sparky_url") or item.get("url") or "").strip() or None
        meal = str(item.get("default_meal_type") or "").strip() or None
        note_raw = item.get("entry_note")
        note = str(note_raw).strip() if note_raw is not None and str(note_raw).strip() else None
        code = str(item.get("code") or "").strip()

        profiles.append(
            UserProfile(
                id=pid,
                name=name,
                sparky_token=token,
                sparky_url=url,
                default_meal_type=meal,
                entry_note=note,
                code=code,
            )
        )

    if not profiles:
        return []

    clean_default_token = (default_token or "").strip()
    if clean_default_token and all(p.sparky_token != clean_default_token for p in profiles):
        default_id = "default"
        if default_id in used_ids:
            suffix = 2
            while f"default-{suffix}" in used_ids:
                suffix += 1
            default_id = f"default-{suffix}"
        default_name = os.environ.get("DEFAULT_PROFILE_NAME", "Default").strip() or "Default"
        profiles.insert(
            0,
            UserProfile(
                id=default_id,
                name=default_name,
                sparky_token=clean_default_token,
                sparky_url=(default_url or "").strip() or None,
            ),
        )

    return profiles


def match_profile_barcode(
    raw_barcode: str,
    profiles: Sequence[UserProfile],
) -> UserProfile | None:
    """Return the matching UserProfile if a scanned barcode is a profile code."""
    if not profiles:
        return None
    clean = (raw_barcode or "").strip().strip('"').strip("'").strip()
    if not clean:
        return None
    lowered = clean.lower()

    for prof in profiles:
        if lowered == prof.effective_code.lower():
            return prof

    for prefix in _PROFILE_PREFIXES:
        if lowered.startswith(prefix):
            target = clean[len(prefix) :].strip().lower()
            if not target:
                return None
            for prof in profiles:
                if target in (prof.id.lower(), prof.name.lower()):
                    return prof
    return None


def encode_code128b_modules(text: str) -> list[int]:
    """Encode printable ASCII text into Code 128B binary bar modules (1=bar, 0=space)."""
    if not text:
        raise ValueError("Code 128B text cannot be empty")
    values: list[int] = [_CODE128_START_B]
    checksum = _CODE128_START_B
    for idx, ch in enumerate(text, start=1):
        code = ord(ch)
        if code < 32 or code > 126:
            raise ValueError(f"Unsupported Code 128B character: {ch!r}")
        sym = code - 32
        values.append(sym)
        checksum += sym * idx
    values.append(checksum % 103)
    values.append(_CODE128_STOP)

    modules: list[int] = [0] * 10  # leading quiet zone
    for sym in values:
        is_bar = True
        for digit in _CODE128_PATTERNS[sym]:
            modules.extend([1 if is_bar else 0] * int(digit))
            is_bar = not is_bar
    modules.extend([0] * 10)  # trailing quiet zone
    return modules


def render_code128_svg(
    text: str,
    *,
    bar_width: int = 2,
    height: int = 64,
) -> str:
    """Render a crisp, self-contained black-on-white Code 128B SVG barcode."""
    modules = encode_code128b_modules(text)
    width = len(modules) * bar_width
    rects: list[str] = []
    pos = 0
    while pos < len(modules):
        if modules[pos] == 1:
            start = pos
            while pos < len(modules) and modules[pos] == 1:
                pos += 1
            x = start * bar_width
            w = (pos - start) * bar_width
            rects.append(f'<rect x="{x}" y="0" width="{w}" height="{height}" fill="#000"/>')
        else:
            pos += 1
    safe_label = html.escape(text)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="Barcode {safe_label}" '
        f'style="max-width:100%;height:auto;background:#fff;display:block;margin:0 auto">'
        + "".join(rects)
        + "</svg>"
    )


def render_profile_cards_html(profiles: Sequence[UserProfile]) -> str:
    """Render a printable HTML sheet of profile barcode stickers (no secrets)."""
    cards_html: list[str] = []
    for prof in profiles:
        safe_name = html.escape(prof.name)
        safe_code = html.escape(prof.effective_code)
        try:
            svg = render_code128_svg(prof.effective_code, bar_width=2, height=72)
        except ValueError:
            svg = f'<div class="err">Barcode characters unsupported for {safe_code}</div>'
        cards_html.append(
            f"""
            <article class="card">
              <div class="who">{safe_name}</div>
              <div class="bc">{svg}</div>
              <div class="code">{safe_code}</div>
            </article>
            """
        )

    body = (
        "\n".join(cards_html)
        if cards_html
        else '<p class="empty">No household profiles are configured yet. '
        "Add entries to <code>profiles</code> in Home Assistant or "
        "<code>PROFILES_JSON</code> in <code>.env</code>.</p>"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Cosori SmartSync — Profile Barcode Cards</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; padding: 20px;
      background: #0f172a; color: #f8fafc;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
    }}
    .bar {{
      max-width: 820px; margin: 0 auto 18px;
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      flex-wrap: wrap;
    }}
    h1 {{ font-size: 18px; margin: 0; }}
    .actions {{ display: flex; gap: 8px; }}
    button, a.btn {{
      padding: 8px 14px; border-radius: 10px; font-size: 13px; font-weight: 700;
      text-decoration: none; cursor: pointer; border: 1px solid #334155;
      background: #1e293b; color: #f8fafc;
    }}
    button.primary {{ background: #38bdf8; color: #082f49; border-color: #38bdf8; }}
    .hint {{ max-width: 820px; margin: 0 auto 18px; font-size: 13px; color: #94a3b8; }}
    .grid {{
      max-width: 820px; margin: 0 auto;
      display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 16px;
    }}
    .card {{
      background: #ffffff; color: #0f172a;
      border: 2px dashed #94a3b8; border-radius: 14px;
      padding: 18px 14px; text-align: center;
      break-inside: avoid; page-break-inside: avoid;
    }}
    .who {{ font-size: 18px; font-weight: 800; margin-bottom: 12px; }}
    .bc {{ padding: 6px 0; }}
    .code {{
      margin-top: 8px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px; color: #475569;
    }}
    .empty {{ max-width: 820px; margin: 32px auto; color: #cbd5e1; }}
    .err {{ font-size: 12px; color: #b91c1c; }}
    @media print {{
      body {{ background: #ffffff; color: #000000; padding: 10mm; }}
      .bar, .hint {{ display: none; }}
      .card {{ border: 1.5px dashed #64748b; }}
    }}
  </style>
</head>
<body>
  <div class="bar">
    <h1>Profile Barcode Stickers</h1>
    <div class="actions">
      <a class="btn" href="./">Back to Scale</a>
      <button type="button" class="primary" onclick="window.print()">Print Cards</button>
    </div>
  </div>
  <p class="hint">Scan a card with any barcode scanner (or the WebUI camera) to switch the active SparkyFitness user. API keys are never printed on these cards.</p>
  <section class="grid">
    {body}
  </section>
</body>
</html>"""
