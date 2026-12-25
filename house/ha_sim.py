"""Judge-mode fake Home Assistant — the same REST surface the real house
exposes, seeded from fixtures. Service calls mutate in-memory state so the
demo visibly 'happens': the kid TV pauses, the calendar gains the fix event,
notifications print to the container log."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from app.policy import load_policy

REPO_ROOT = Path(__file__).resolve().parent.parent

app = FastAPI(title="ha-sim")

STATES: dict[str, dict[str, Any]] = {}
CALENDAR: list[dict[str, Any]] = []
SERVICE_LOG: list[dict[str, Any]] = []
TODO: list[dict[str, Any]] = []


def _load() -> None:
    snap = json.loads((REPO_ROOT / "fixtures" / "ha_snapshot.json").read_text())
    for s in snap:
        STATES[s["entity_id"]] = s
    CALENDAR.extend(json.loads((REPO_ROOT / "fixtures" / "calendar.json").read_text()))


def _noon(n: int) -> datetime:
    """Noon n days from now, on the house's clock: these two move with it."""
    now = datetime.now(load_policy(REPO_ROOT / "config" / "policy.yaml").tz)
    return now.replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=n)


def _school() -> list[dict[str, Any]]:
    return [{"summary": "No School - Teacher Work Day",
             "start": {"date": _noon(1).date().isoformat()}, "end": {"date": _noon(2).date().isoformat()}}]


def _forecast() -> list[dict[str, Any]]:
    days = [("cloudy", 41, 34, 10), ("snowy", 33, 24, 80), ("partlycloudy", 35, 22, 5), ("sunny", 38, 25, 0)]
    return [
        {"datetime": _noon(n).isoformat(), "condition": sky, "temperature": high, "templow": low,
         "precipitation_probability": rain}
        for n, (sky, high, low, rain) in enumerate(days)
    ]


_load()


@app.get("/api/")
async def health() -> dict[str, str]:
    return {"message": "API running."}


@app.get("/api/states")
async def states() -> list[dict[str, Any]]:
    return list(STATES.values())


@app.get("/api/states/{entity_id}")
async def state(entity_id: str) -> dict[str, Any]:
    return STATES.get(
        entity_id, {"entity_id": entity_id, "state": "", "attributes": {}}
    )


@app.get("/api/calendars/{entity_id}")
async def calendar(entity_id: str) -> list[dict[str, Any]]:
    return _school() if entity_id == "calendar.school_district" else CALENDAR


@app.post("/api/services/{domain}/{service}")
async def call_service(domain: str, service: str, request: Request) -> Any:
    data = await request.json()
    SERVICE_LOG.append({"domain": domain, "service": service, "data": data})
    print(f"[ha-sim] service call: {domain}.{service} {json.dumps(data)[:200]}")

    if domain == "media_player" and service == "media_pause":
        eid = data.get("entity_id", "")
        if eid in STATES:
            STATES[eid]["state"] = "paused"
            print(f"[ha-sim] ▶⏸  {eid} is now PAUSED")
    elif domain == "calendar" and service == "create_event":
        CALENDAR.append(
            {
                "summary": data.get("summary", ""),
                "start": {"dateTime": data.get("start_date_time", "")},
                "end": {"dateTime": data.get("end_date_time", "")},
                "description": data.get("description", ""),
            }
        )
        print(f"[ha-sim] 📅 calendar event created: {data.get('summary')}")
    elif domain == "notify":
        print(f"[ha-sim] 📱 NOTIFICATION → {service}: {data.get('title')} | {data.get('message')}")
    elif service in ("get_items", "get_forecasts") and "return_response" not in request.query_params:
        raise HTTPException(400, "Service call requires responses but caller did not ask for responses")    # as the real one
    elif domain == "weather" and service == "get_forecasts":
        return {"changed_states": [], "service_response": {data.get("entity_id", ""): {"forecast": _forecast()}}}
    elif domain == "todo" and service == "get_items":
        items = [i for i in TODO if i["status"] in data.get("status", ["needs_action"])]
        return {"changed_states": [], "service_response": {data.get("entity_id", ""): {"items": items}}}
    elif domain == "todo" and service == "add_item":
        TODO.append({"summary": data["item"], "uid": f"sim-{len(TODO) + 1}", "status": "needs_action",
                     "due": data.get("due_date", "")})
        print(f"[ha-sim] ☐ to-do added: {data['item']}")
    elif domain == "todo" and service == "update_item":
        for item in TODO:
            if data["item"] in (item["uid"], item["summary"]):
                item["status"] = data.get("status", item["status"])
                print(f"[ha-sim] {'☑' if item['status'] == 'completed' else '☐'} {item['summary']}")
                break
    elif domain == "input_text" and service == "set_value":
        eid = data.get("entity_id", "")
        STATES.setdefault(eid, {"entity_id": eid, "attributes": {}})["state"] = data.get(
            "value", ""
        )
    return []


@app.get("/service_log")
async def service_log() -> list[dict[str, Any]]:
    return SERVICE_LOG
