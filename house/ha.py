"""Minimal Home Assistant REST client (Bearer long-lived token). REST only —
the house never opens an inbound socket; everything is polling.

This is the only file that talks to Home Assistant, and _request is the only
place that does. With SAVE_ONLY on, _request lets nothing through but reads, and
call_service writes to a file what it would have sent. See docs/SAVE_ONLY.md."""

from __future__ import annotations

import json
import os
from collections import deque
from datetime import datetime
from typing import Any

import httpx

from house import config

# Home Assistant answers these two only to a POST, but they change nothing.
_READS_BY_POST = {"services/todo/get_items", "services/weather/get_forecasts"}
requests_made: deque[str] = deque(maxlen=10_000)    # for house/look.py to show


class SaveOnlyError(RuntimeError):
    """Something tried to change Home Assistant while SAVE_ONLY is on."""


def _request(method: str, path: str, timeout: int, **kwargs: Any) -> httpx.Response:
    if config.SAVE_ONLY and method != "GET" and not (method == "POST" and path in _READS_BY_POST):
        raise SaveOnlyError(f"{method} {path} was not sent: SAVE_ONLY is on")
    send = {"GET": httpx.get, "POST": httpx.post}[method]           # nothing here uses another one
    requests_made.append(f"{method} /api/{path}")
    headers = {"Authorization": f"Bearer {config.HA_TOKEN}", "Content-Type": "application/json"}
    return send(f"{config.HA_URL}/api/{path}", headers=headers, timeout=timeout, **kwargs)


def save_to_file(name: str, text: str) -> None:
    """Adds to a file in SAVED_DIR. It has real names in it, so only this user may read it."""
    config.SAVED_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    path = config.SAVED_DIR / name
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8") as f:
        if os.name == "posix":          # a file that was already there keeps its own mode
            os.fchmod(f.fileno(), 0o600)
        f.write(text + "\n")


def _save(call: str, data: dict[str, Any]) -> None:
    """Raises if it cannot write, and then the message is neither sent nor saved."""
    now = datetime.now().astimezone()
    save_to_file(f"messages-{now.date()}.jsonl", json.dumps(
        {"at": now.isoformat(timespec="seconds"), "call": call, "data": data}, ensure_ascii=False))
    print(f"[ha] saved, not sent: {call.partition('.')[0]}")       # the rest can be the name of a phone


def get_states() -> list[dict[str, Any]]:
    r = _request("GET", "states", 15)
    r.raise_for_status()
    return r.json()


def get_state(entity_id: str) -> dict[str, Any] | None:
    r = _request("GET", f"states/{entity_id}", 10)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def call_service(domain: str, service: str, data: dict[str, Any]) -> Any:
    """The only way to change something at home or to reach a phone."""
    if config.SAVE_ONLY:
        _save(f"{domain}.{service}", data)
        return []
    r = _request("POST", f"services/{domain}/{service}", 20, json=data)
    r.raise_for_status()
    try:
        return r.json()
    except ValueError:                  # it is done, and an error here would have it done again
        return []


def install_automation(automation_id: str, automation: dict[str, Any]) -> Any:
    r = _request("POST", f"config/automation/config/{automation_id}", 20, json=automation)
    r.raise_for_status()
    return r.json()


def get_todo_items(entity_id: str) -> list[dict[str, Any]]:
    """Open and completed items, each with summary, uid and status."""
    r = _request("POST", "services/todo/get_items", 15, params={"return_response": ""},
                 json={"entity_id": entity_id, "status": ["needs_action", "completed"]})
    r.raise_for_status()
    return r.json()["service_response"][entity_id]["items"]


def get_forecast(entity_id: str, kind: str) -> list[dict[str, Any]]:
    """kind: daily, twice_daily or hourly. Not every weather entity has all three."""
    r = _request("POST", "services/weather/get_forecasts", 15, params={"return_response": ""},
                 json={"entity_id": entity_id, "type": kind})
    r.raise_for_status()
    return r.json()["service_response"][entity_id]["forecast"]


def get_calendar_events(entity_id: str, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
    r = _request("GET", f"calendars/{entity_id}", 15, params={"start": start_iso, "end": end_iso})
    if r.status_code == 404:
        return []
    r.raise_for_status()
    return r.json()
