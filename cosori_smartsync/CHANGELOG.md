# Changelog

## 0.2.3
- Added optional WebUI & HTTP API password protection (`WEB_PASSWORD` / `web_password`) with a dark-mode login screen, 30-day signed `HttpOnly` cookie, and `Authorization: Bearer` / `X-API-Key` / Basic Auth support for iOS Shortcuts and `curl`.
- Added `AUTH_BYPASS_HOSTS` / `auth_bypass_hosts` for bypassing auth by IP, CIDR subnet, or hostname (resolved via DNS with a 60s cache).
- Home Assistant Ingress requests (`172.30.32.2` with `X-Ingress-Path`) automatically bypass the login screen.

## 0.2.2
- Fixed a BlueZ/Linux disconnect race where a transient/pre-connect `Connected=False` callback during `connect()` dropped the scale immediately in the UI and Home Assistant while leaving it connected in BlueZ.
- Suppressed noisy `GET /status` 200 OK polling lines from access logs (still visible when `log_level: DEBUG`).
- Simplified Home Assistant configuration UI: only essential options show upfront; optional/advanced fields are hidden under "Show unused optional configuration options" with friendly descriptions in `translations/en.yaml`.
- Added Bluetooth auto-discovery / "no MAC needed" guidance to `DOCS.md`.

## 0.2.1
- Fixed Home Assistant App Docker build by removing deprecated `build.yaml` and declaring `FROM python:3.13-slim` directly in `Dockerfile` (previously Supervisor fell back to Alpine `ghcr.io/home-assistant/base:latest`).

## 0.2.0
- Packaged as a Home Assistant App (Add-on) with Ingress sidebar UI, BlueZ `host_dbus`, USB/udev support, and Supervisor MQTT auto-discovery.
- Added standalone Docker Compose and Linux `systemd` deployment files.
- Added optional Linux `evdev` HID barcode scanner reader (`SCANNER_DEVICE=auto` or `/dev/input/...`).
- Updated `ui.html` to use relative API URLs for seamless Home Assistant Ingress support.

## 0.1.0
- Initial VSV3 BLE client, SparkyFitness REST integration, mobile kitchen UI, and Home Assistant MQTT Auto-Discovery bridge.
