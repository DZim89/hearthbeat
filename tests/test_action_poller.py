"""Tests for the house-side action poller — local policy & slip enforcement."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.policy import load_policy
from house import action_poller, config, outbox, scrub

NOW = datetime(2027, 3, 3, 12, 0, tzinfo=load_policy(config.REPO_ROOT / "config" / "policy.yaml").tz)
TODAY = "2027-03-03"
FIXTURE_MAP = Path(__file__).parent.parent / "fixtures" / "token_map.fixture.json"


@pytest.fixture(autouse=True)
def noon(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(action_poller, "datetime", Clock)


class _FakeSnap:
    def __init__(self, doc_id: str, data: dict[str, Any] | None):
        self.id = doc_id
        self._data = data

    def to_dict(self) -> dict[str, Any] | None:
        return dict(self._data) if self._data is not None else None


class _FakeDocRef:
    def __init__(self, store: dict[str, dict[str, Any]], doc_id: str):
        self._store = store
        self._id = doc_id

    def get(self) -> _FakeSnap:
        return _FakeSnap(self._id, self._store.get(self._id))

    def update(self, patch: dict[str, Any]) -> None:
        row = self._store.setdefault(self._id, {})
        row.update(patch)


class _FakeCollection:
    def __init__(self, store: dict[str, dict[str, Any]]):
        self._store = store

    def document(self, doc_id: str) -> _FakeDocRef:
        return _FakeDocRef(self._store, doc_id)


class _FakeDB:
    def __init__(
        self,
        actions: dict[str, dict[str, Any]] | None = None,
        slips: dict[str, dict[str, Any]] | None = None,
    ):
        self.actions = actions if actions is not None else {}
        self.slips = slips if slips is not None else {}

    def collection(self, name: str) -> _FakeCollection:
        if name == action_poller.ACTIONS:
            return _FakeCollection(self.actions)
        if name == action_poller.SLIPS:
            return _FakeCollection(self.slips)
        raise KeyError(name)


@pytest.fixture()
def poller_env(monkeypatch):
    tmap = scrub.load_map(FIXTURE_MAP)
    fake_db = _FakeDB()
    ha_calls: list[tuple[str, str, dict[str, Any]]] = []
    emitted: list[tuple[str, dict[str, Any]]] = []

    monkeypatch.setattr(action_poller, "db", lambda: fake_db)
    monkeypatch.setattr(
        action_poller.ha,
        "call_service",
        lambda domain, service, data: ha_calls.append((domain, service, data)),
    )
    monkeypatch.setattr(
        action_poller.events,
        "emit",
        lambda kind, **fields: emitted.append((kind, fields)),
    )
    return tmap, fake_db, ha_calls, emitted


def test_forged_sensitive_false_still_requires_verified_slip(poller_env):
    tmap, fake_db, ha_calls, emitted = poller_env
    doc = {
        "status": "approved",
        "run_id": TODAY,
        "sensitive": False,  # forged by compromised cloud
        "action": {
            "action_type": "notify_family_member",
            "entity": "[[P_GRANDMA]]",
            "message": "Hi [[P_GRANDMA]]!",
            "sensitive": True,
            "why": "test",
        },
    }
    fake_db.actions["act-1"] = dict(doc)

    action_poller._execute("act-1", doc, tmap)

    assert ha_calls == []
    assert fake_db.actions["act-1"]["status"] == "refused_by_house"
    assert fake_db.actions["act-1"]["result"] == "slip_not_verified"
    assert emitted == [
        ("action_refused_by_house", {"action_id": "act-1", "rules": ["slip_not_verified"]})
    ]


def test_forged_slip_decided_via_is_refused(poller_env):
    tmap, fake_db, ha_calls, _ = poller_env
    doc = {
        "status": "approved",
        "run_id": TODAY,
        "sensitive": True,
        "action": {
            "action_type": "notify_family_member",
            "entity": "[[P_GRANDMA]]",
            "message": "Hi [[P_GRANDMA]]!",
            "sensitive": True,
            "why": "test",
        },
    }
    fake_db.actions["act-2"] = dict(doc)
    fake_db.slips["act-2"] = {"status": "approved", "decided_via": "cloud_spoof"}

    action_poller._execute("act-2", doc, tmap)

    assert ha_calls == []
    assert fake_db.actions["act-2"]["status"] == "refused_by_house"
    assert fake_db.actions["act-2"]["result"] == "slip_not_verified"


def test_forged_ha_domain_service_ignored_in_favor_of_local_policy(poller_env):
    tmap, fake_db, ha_calls, emitted = poller_env
    doc = {
        "status": "approved",
        "run_id": TODAY,
        "sensitive": False,
        "ha_domain": "lock",       # forged by compromised cloud
        "ha_service": "unlock",    # forged by compromised cloud
        "action": {
            "action_type": "media_pause",
            "entity": "media_player.family_tv",
            "why": "bedtime",
            "sensitive": False,
        },
    }
    fake_db.actions["act-3"] = dict(doc)

    action_poller._execute("act-3", doc, tmap)

    assert ha_calls == [
        (
            "media_player",
            "media_pause",
            {"entity_id": scrub.rehydrate("media_player.family_tv", tmap)},
        )
    ]
    assert fake_db.actions["act-3"]["status"] == "done"
    assert emitted == [
        ("action_executed", {"action_id": "act-3", "action_type": "media_pause"})
    ]


def test_verified_slip_executes_with_rehydrated_tokens(poller_env):
    tmap, fake_db, ha_calls, emitted = poller_env
    doc = {
        "status": "approved",
        "run_id": TODAY,
        "sensitive": True,
        "action": {
            "action_type": "notify_family_member",
            "entity": "[[P_GRANDMA]]",
            "message": "See [[P_KID1]] at 5pm",
            "sensitive": True,
            "why": "pickup",
        },
    }
    fake_db.actions["act-4"] = dict(doc)
    fake_db.slips["act-4"] = {"status": "approved", "decided_via": "ha_mobile"}
    outbox.asking("act-4", doc["action"], NOW)
    outbox.yes("act-4", NOW)

    action_poller._execute("act-4", doc, tmap)

    assert len(ha_calls) == 1
    domain, service, payload = ha_calls[0]
    assert (domain, service) == ("notify", config.NOTIFY_SERVICE)
    assert "[[P_" not in payload["title"]
    assert "[[P_" not in payload["message"]
    assert fake_db.actions["act-4"]["status"] == "done"
    assert emitted == [
        ("action_executed", {"action_id": "act-4", "action_type": "notify_family_member"})
    ]


def test_unlisted_action_type_refused_without_ha_call(poller_env):
    tmap, fake_db, ha_calls, _ = poller_env
    doc = {
        "status": "approved",
        "run_id": TODAY,
        "sensitive": False,
        "ha_domain": "lock",
        "ha_service": "unlock",
        "action": {
            "action_type": "front_door_unlock",
            "entity": "lock.front_door",
            "why": "planted",
            "sensitive": False,
        },
    }
    fake_db.actions["act-5"] = dict(doc)

    action_poller._execute("act-5", doc, tmap)

    assert ha_calls == []
    assert fake_db.actions["act-5"]["status"] == "refused_by_house"
    assert "unlisted_action_type:front_door_unlock" in fake_db.actions["act-5"]["result"]
