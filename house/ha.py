"""Minimal Home Assistant REST client (Bearer long-lived token). REST only —
the house never opens an inbound socket; everything is polling."""

from __future__ import annotations

from typing import Any

import httpx

from house import config


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {config.HA_TOKEN}",
        "Content-Type": "application/json",
    }


def get_states() -> list[dict[str, Any]]:
    r = httpx.get(f"{config.HA_URL}/api/states", headers=_headers(), timeout=15)
    r.raise_for_status()
    return r.json()


def get_state(entity_id: str) -> dict[str, Any] | None:
    r = httpx.get(
        f"{config.HA_URL}/api/states/{entity_id}", headers=_headers(), timeout=10
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def call_service(domain: str, service: str, data: dict[str, Any]) -> Any:
    r = httpx.post(
        f"{config.HA_URL}/api/services/{domain}/{service}",
        headers=_headers(),
        json=data,
        timeout=20,
    )
    r.raise_for_status()
    return r.json()


def get_todo_items(entity_id: str) -> list[dict[str, Any]]:
    """Open and completed items, each with summary, uid and status."""
    r = httpx.post(
        f"{config.HA_URL}/api/services/todo/get_items",
        headers=_headers(),
        params={"return_response": ""},
        json={"entity_id": entity_id, "status": ["needs_action", "completed"]},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["service_response"][entity_id]["items"]


def get_forecast(entity_id: str, kind: str) -> list[dict[str, Any]]:
    """kind: daily, twice_daily or hourly. Not every weather entity has all three."""
    r = httpx.post(
        f"{config.HA_URL}/api/services/weather/get_forecasts",
        headers=_headers(),
        params={"return_response": ""},
        json={"entity_id": entity_id, "type": kind},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["service_response"][entity_id]["forecast"]


def get_calendar_events(entity_id: str, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
    r = httpx.get(
        f"{config.HA_URL}/api/calendars/{entity_id}",
        headers=_headers(),
        params={"start": start_iso, "end": end_iso},
        timeout=15,
    )
    if r.status_code == 404:
        return []
    r.raise_for_status()
    return r.json()
