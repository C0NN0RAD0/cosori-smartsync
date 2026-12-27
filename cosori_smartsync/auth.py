"""Optional password authentication and IP/CIDR/hostname bypass for the WebUI & API.

When `WEB_PASSWORD` is empty (default), authentication is disabled.
When `WEB_PASSWORD` is set:
- Home Assistant Ingress requests (from `172.30.32.2` with `X-Ingress-Path`) are
  automatically bypassed so users aren't prompted twice inside Home Assistant.
- Client IPs matching `AUTH_BYPASS_HOSTS` (comma/whitespace-separated IPs, CIDRs,
  or hostnames resolved by DNS with a 60s TTL cache) bypass auth.
- Browsers sign in via a dark-mode login screen (`POST auth/login`) that sets a
  signed `HttpOnly` cookie valid for 30 days.
- API clients (iOS Shortcuts, `curl`) can pass `Authorization: Bearer <password>`,
  `X-API-Key: <password>`, or HTTP Basic Auth.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import os
import re
import socket
import time

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_SPLIT_RE = re.compile(r"[,\s]+")
_DEFAULT_COOKIE_MAX_AGE = 30 * 86400
_DNS_CACHE_TTL_SECONDS = 60.0


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _parse_host_list(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(token for token in _SPLIT_RE.split(raw.strip()) if token)


def _normalize_ip(raw_ip: str | None) -> IPAddress | None:
    if not raw_ip:
        return None
    try:
        addr = ipaddress.ip_address(raw_ip.strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


@dataclass(slots=True)
class AuthConfig:
    """Authentication configuration loaded from environment variables."""

    password: str = ""
    bypass_hosts: tuple[str, ...] = ()
    bypass_hosts_only: bool = False
    cookie_max_age_seconds: int = _DEFAULT_COOKIE_MAX_AGE

    @classmethod
    def from_env(cls) -> AuthConfig:
        return cls(
            password=os.environ.get("WEB_PASSWORD", ""),
            bypass_hosts=_parse_host_list(os.environ.get("AUTH_BYPASS_HOSTS")),
            bypass_hosts_only=_parse_bool(os.environ.get("AUTH_BYPASS_HOSTS_ONLY"), False),
        )


class AuthManager:
    """Stateless HMAC session auth + IP/CIDR/hostname/HA-Ingress bypass."""

    COOKIE_NAME = "cosori_session"
    HA_INGRESS_IP = ipaddress.ip_address("172.30.32.2")

    def __init__(self, config: AuthConfig) -> None:
        self.config = config
        self._signing_key = hashlib.sha256(
            f"cosori-smartsync-session:{config.password}".encode("utf-8")
        ).digest()

        self._networks: list[IPNetwork] = []
        self._hostnames: list[str] = []
        for entry in config.bypass_hosts:
            try:
                self._networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                self._hostnames.append(entry.lower())

        self._dns_cache: dict[str, tuple[float, frozenset[IPAddress]]] = {}

    @property
    def password_enabled(self) -> bool:
        """True when a non-empty web password is configured."""
        return bool(self.config.password)

    @property
    def enabled(self) -> bool:
        """True when password auth or bypass-hosts-only mode is active."""
        return bool(self.config.password) or self.config.bypass_hosts_only

    def verify_password(self, candidate: str) -> bool:
        """Constant-time password verification."""
        if not self.password_enabled or not candidate:
            return False
        return hmac.compare_digest(
            candidate.encode("utf-8"),
            self.config.password.encode("utf-8"),
        )

    def create_session_token(self, now: int | None = None) -> str:
        """Create a signed `<expiry>.<hmac_hex>` cookie token."""
        ts = int(time.time()) if now is None else int(now)
        expiry = ts + self.config.cookie_max_age_seconds
        sig = hmac.new(
            self._signing_key,
            str(expiry).encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return f"{expiry}.{sig}"

    def verify_session_token(self, token: str | None, now: int | None = None) -> bool:
        """Verify token signature and expiry in constant time."""
        if not self.password_enabled or not token or "." not in token:
            return False
        exp_str, sig = token.split(".", 1)
        if not exp_str.isdigit() or not sig:
            return False
        expiry = int(exp_str)
        ts = int(time.time()) if now is None else int(now)
        if expiry < ts:
            return False
        expected = hmac.new(
            self._signing_key,
            exp_str.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(sig, expected)

    def is_ha_ingress(self, client_ip: str | None, headers: Mapping[str, str]) -> bool:
        """True only when proxied by HA Supervisor (`172.30.32.2`) with `X-Ingress-Path`."""
        addr = _normalize_ip(client_ip)
        if addr is None or addr != self.HA_INGRESS_IP:
            return False
        ingress_path = headers.get("x-ingress-path", "").strip()
        return bool(ingress_path)

    async def is_bypassed(self, client_ip: str | None, headers: Mapping[str, str]) -> bool:
        """True if the request originates from HA Ingress or a configured bypass host/IP."""
        if self.is_ha_ingress(client_ip, headers):
            return True

        addr = _normalize_ip(client_ip)
        if addr is None:
            return False

        for net in self._networks:
            if addr in net:
                return True

        for hostname in self._hostnames:
            resolved = await self._resolve_hostname(hostname)
            if addr in resolved:
                return True

        return False

    async def _resolve_hostname(self, hostname: str) -> frozenset[IPAddress]:
        now = time.monotonic()
        cached = self._dns_cache.get(hostname)
        if cached is not None and (now - cached[0]) < _DNS_CACHE_TTL_SECONDS:
            return cached[1]

        ips: set[IPAddress] = set()
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, hostname, None)
            for info in infos:
                sockaddr = info[4]
                if sockaddr:
                    norm = _normalize_ip(sockaddr[0])
                    if norm is not None:
                        ips.add(norm)
        except OSError:
            # Fail closed if DNS resolution fails
            pass

        result = frozenset(ips)
        self._dns_cache[hostname] = (now, result)
        return result

    def is_authenticated(
        self,
        headers: Mapping[str, str],
        cookies: Mapping[str, str],
    ) -> bool:
        """Check session cookie, Bearer token, X-API-Key, or HTTP Basic Auth."""
        if not self.password_enabled:
            return False

        # 1. Signed session cookie
        token = cookies.get(self.COOKIE_NAME)
        if self.verify_session_token(token):
            return True

        # 2. X-API-Key header
        api_key = headers.get("x-api-key", "")
        if api_key and self.verify_password(api_key):
            return True

        # 3. Authorization header (Bearer or Basic)
        auth_header = headers.get("authorization", "").strip()
        if not auth_header:
            return False

        scheme, _, value = auth_header.partition(" ")
        scheme_lower = scheme.lower()
        value = value.strip()

        if scheme_lower == "bearer" and value:
            return self.verify_password(value)

        if scheme_lower == "basic" and value:
            try:
                decoded = base64.b64decode(value).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return False
            _, sep, password = decoded.partition(":")
            candidate = password if sep else decoded
            return self.verify_password(candidate)

        return False


LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="theme-color" content="#0f172a" />
  <title>Cosori SmartSync — Sign In</title>
  <style>
    :root {
      --bg: #0f172a;
      --card: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --red: #ef4444;
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    html, body {
      margin: 0; padding: 0;
      background: var(--bg); color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
      min-height: 100vh;
      display: flex; align-items: center; justify-content: center;
    }
    .card {
      width: calc(100% - 28px); max-width: 380px;
      background: var(--card); border: 1px solid var(--border);
      border-radius: 16px; padding: 24px 20px;
    }
    h1 { margin: 0 0 6px; font-size: 20px; font-weight: 700; letter-spacing: -0.01em; }
    p { margin: 0 0 18px; font-size: 13px; color: var(--muted); }
    input[type="password"] {
      width: 100%; height: 44px; border-radius: 12px;
      border: 1px solid var(--border); background: var(--bg); color: var(--text);
      padding: 0 12px; font-size: 16px; outline: none;
    }
    input:focus { border-color: var(--accent); }
    button {
      width: 100%; height: 44px; margin-top: 12px;
      border-radius: 12px; border: none;
      background: var(--accent); color: #082f49;
      font-size: 15px; font-weight: 700; cursor: pointer;
    }
    button:disabled { opacity: 0.6; cursor: wait; }
    .err {
      display: none; margin-top: 12px; padding: 10px 12px;
      border-radius: 10px; font-size: 13px; font-weight: 600;
      border: 1px solid rgba(239,68,68,0.5);
      background: rgba(239,68,68,0.14); color: #fecaca;
    }
    .err.show { display: block; }
  </style>
</head>
<body>
  <main class="card">
    <h1>Cosori SmartSync</h1>
    <p>Enter your password to access the kitchen scale dashboard.</p>
    <form id="loginForm">
      <input id="pwInput" type="password" autocomplete="current-password" placeholder="Password" autofocus required />
      <button id="submitBtn" type="submit">Unlock</button>
    </form>
    <div id="errBox" class="err" role="alert"></div>
  </main>
  <script>
    const form = document.getElementById("loginForm");
    const pw = document.getElementById("pwInput");
    const btn = document.getElementById("submitBtn");
    const err = document.getElementById("errBox");

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      err.className = "err";
      btn.disabled = true;
      try {
        const res = await fetch("auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ password: pw.value }),
        });
        if (res.ok) {
          window.location.reload();
          return;
        }
        err.textContent = res.status === 401 ? "Incorrect password." : `Sign-in failed (HTTP ${res.status}).`;
        err.className = "err show";
        pw.select();
      } catch (_) {
        err.textContent = "Could not reach bridge server.";
        err.className = "err show";
      } finally {
        btn.disabled = false;
      }
    });
  </script>
</body>
</html>
"""
