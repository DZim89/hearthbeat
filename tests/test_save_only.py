"""With SAVE_ONLY on, Home Assistant is read and nothing at home changes. Runs
against the simulated Home Assistant over its real REST surface."""

import ast
import json
import os
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import stores
from app.policy import load_policy
from house import action_poller as poller
from house import (
    ahead,
    briefings,
    config,
    events,
    ha,
    ha_sim,
    look,
    mail_guard,
    privacy_gateway,
    run_all,
    scrub,
    setup_ha,
    todo,
    trust,
)

ROOT = Path(__file__).parent.parent
TMAP = scrub.load_map(ROOT / "fixtures" / "token_map.fixture.json")
POLICY = load_policy(ROOT / "config" / "policy.yaml")
READS = {"services/todo/get_items", "services/weather/get_forecasts"}


class Wire:
    """Everything that really goes out to Home Assistant."""

    def __init__(self, monkeypatch):
        client, self.sent = TestClient(ha_sim.app), []

        def through(method):
            def call(url, **kw):
                assert url.startswith(config.HA_URL + "/api/")
                path = url.removeprefix(config.HA_URL + "/api/")
                self.sent.append((method, path))
                kw.pop("headers"), kw.pop("timeout")
                return client.request(method, "/api/" + path, **kw)
            return call

        def never(*a, **kw):
            raise AssertionError("not one of the two ways this file may use")

        for name in ("put", "patch", "delete", "request", "stream", "Client", "AsyncClient"):
            monkeypatch.setattr(httpx, name, never)
        monkeypatch.setattr(ha, "httpx", MagicMock(get=through("GET"), post=through("POST")))

    @property
    def changes(self):
        return [(m, p) for m, p in self.sent if m != "GET" and p not in READS]


@pytest.fixture()
def wire(monkeypatch, tmp_path):
    for name, value in (("TODO", []), ("SERVICE_LOG", []), ("CALENDAR", list(ha_sim.CALENDAR)),
                        ("STATES", json.loads(json.dumps(ha_sim.STATES)))):
        monkeypatch.setattr(ha_sim, name, value)
    for name, value in (
        ("TOKEN_MAP_PATH", ROOT / "fixtures" / "token_map.fixture.json"),
        ("MEMBERS_PATH", ROOT / "fixtures" / "members.fixture.yaml"),
        ("AHEAD_PATH", ROOT / "fixtures" / "ahead.fixture.yaml"),
        ("AHEAD_STATE_PATH", tmp_path / "ahead.json"), ("TODO_PATH", tmp_path / "todo.json"),
        ("TRUST_PATH", tmp_path / "trust.json"), ("PREVIEW_DIR", tmp_path / "previews"),
        ("SAVED_DIR", tmp_path / "saved"), ("WATCH_DIR", tmp_path / "inbox"),
        ("TODO_ENTITY", "todo.hearthbeat"), ("SAVE_ONLY", True),
    ):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(poller, "db", MagicMock())
    monkeypatch.setattr(events, "emit", lambda *a, **kw: None)
    monkeypatch.setattr(privacy_gateway, "detect_pii", lambda text: ([], "test"))
    return Wire(monkeypatch)


def _saved(tmp_path):
    return [json.loads(line) for p in sorted((tmp_path / "saved").glob("messages-*.jsonl"))
            for line in p.read_text(encoding="utf-8").splitlines()]


def _action(kind, entity, **more):
    return {"run_id": f"{datetime.now(POLICY.tz):%Y-%m-%d}", "action": {
        "action_type": kind, "entity": entity, "when": "now", "why": "a test", **more}}


def _everything_that_sends(monkeypatch):
    """Every way this house has to change something, once each."""
    noon = MagicMock(wraps=datetime)
    noon.now.side_effect = lambda tz=None: datetime(2027, 3, 3, 19, 5, tzinfo=tz or POLICY.tz)
    for module in (poller, ahead, briefings):
        monkeypatch.setattr(module, "datetime", noon)
    today = date(2027, 3, 3)
    item = {"about": ["[[P_KID1]]"], "topic": "school", "text": "Your slip is due.", "to_do": True, "due": "2027-03-04"}
    for doc in (
        _action("media_pause", "media_player.family_tv"),
        _action("calendar_create_event", "calendar.hearthbeat_family", title="[hearthbeat] Move dinner",
                start_iso="2027-03-04T17:00:00", end_iso="2027-03-04T18:00:00"),
        _action("send_briefing", "[[P_DAD]]", message="[[P_KID1]] has a slip due."),
    ):
        poller._execute("x", {**doc, "run_id": "2027-03-03", "items": [item]}, TMAP)
    poller.db().collection().where().get.return_value = [MagicMock(
        id="s", to_dict=lambda: {"message": "Dinner at 7?", "target": "[[P_GRANDMA]]"})]
    poller._notify_slips(TMAP)
    monkeypatch.setattr(trust, "reports", lambda: [("k", {"title": "t", "message": "m"})])
    monkeypatch.setattr(trust, "reported", lambda kind: None)
    poller._report_trusted(TMAP)
    monkeypatch.setattr(trust, "answer", lambda *a: "Done.")
    poller._answer_about_trust(trust.STOP + "k")
    monkeypatch.setattr(trust, "record", lambda *a: "k")
    monkeypatch.setattr(trust, "offer_message", lambda *a: {"title": "t", "message": "m"})
    poller._count_towards_trust({}, True)
    ha_sim.STATES[config.APPROVAL_HELPER]["state"] = "HEARTH_SOMETHING_OLD"
    poller._check_approval_helper()
    monkeypatch.setattr(mail_guard, "held_notice", lambda older_than_s=0: ("One email was held.", []))
    poller._tell_about_held_mail()
    todo.add_new([item], TMAP, today)
    todo._save([{"id": "a", "list": "todo.hearthbeat", "who": "[[P_KID1]]", "text": "Slip", "uid": "sim-1",
                 "due": "", "added": "2027-03-03", "done_on": ""}])
    ha_sim.TODO.append({"summary": "Riley: Slip", "uid": "sim-1", "status": "needs_action", "due": ""})
    poller._answer_about_to_do(todo.DONE + "a")
    ahead.tonight(POLICY, TMAP)
    setup_ha.seed_calendar()


def test_nothing_changes_at_home(wire, monkeypatch, tmp_path):
    _everything_that_sends(monkeypatch)
    assert wire.changes == []
    assert not [c for c in ha_sim.SERVICE_LOG if f"services/{c['domain']}/{c['service']}" not in READS]
    calls = [s["call"] for s in _saved(tmp_path)]
    assert {c.split(".")[0] for c in calls} == {"media_player", "calendar", "notify", "todo", "input_text"}
    assert {"todo.add_item", "todo.update_item", "notify.hearth_test_kid1"} <= set(calls)


def test_the_same_steps_do_send_when_it_is_off(wire, monkeypatch, tmp_path):
    """So that the test above cannot pass because nothing was tried."""
    _everything_that_sends(monkeypatch)
    saved = {s["call"] for s in _saved(tmp_path)}
    (tmp_path / "todo.json").unlink()
    monkeypatch.setattr(ha_sim, "TODO", [])
    monkeypatch.setattr(config, "SAVE_ONLY", False)
    monkeypatch.setattr(config, "AHEAD_STATE_PATH", tmp_path / "other.json")
    _everything_that_sends(monkeypatch)
    assert {p.removeprefix("services/").replace("/", ".") for _, p in wire.changes} == saved


def test_what_is_saved_is_what_would_have_been_sent(wire, tmp_path):
    data = {"title": "Jórdan", "message": "Hi", "data": {"actions": [{"action": "HEARTH_X", "title": "Approve"}]}}
    assert ha.call_service("notify", "mobile_app_test", data) == []
    (row,) = _saved(tmp_path)
    assert (row["call"], row["data"]) == ("notify.mobile_app_test", data)
    assert datetime.fromisoformat(row["at"]).tzinfo
    if os.name == "posix":
        (path,) = (tmp_path / "saved").glob("*.jsonl")
        assert path.stat().st_mode & 0o077 == 0


def test_a_full_disk_sends_nothing_either(wire, monkeypatch):
    monkeypatch.setattr(ha.os, "open", MagicMock(side_effect=OSError("no space")))
    with pytest.raises(OSError):
        ha.call_service("notify", "mobile_app_test", {})
    assert wire.sent == []


@pytest.mark.parametrize("method, path", [
    ("POST", "services/notify/mobile_app_test"), ("POST", "services/todo/add_item"), ("POST", "states/light.den"),
    ("POST", "services/todo/get_items/../../lock/unlock"), ("POST", "events/anything"),
    ("PUT", "services/todo/get_items"), ("DELETE", "states/light.den"),
])
def test_the_way_out_is_closed_to_everything_but_reads(wire, method, path):
    with pytest.raises(ha.SaveOnlyError):
        ha._request(method, path, 5)
    assert wire.sent == []


def test_reads_still_work(wire):
    assert ha.get_states() and ha.get_state("weather.home")
    assert ha.get_calendar_events("calendar.hearthbeat_family", "a", "b")
    assert ha.get_forecast("weather.home", "daily") and ha.get_todo_items("todo.hearthbeat") == []


def test_only_these_files_talk_to_the_network():
    """A new way out has to be added here, and then somebody thinks about this switch."""
    found = set()
    for path in sorted((ROOT / "house").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if {n.split(".")[0] for n in names} & {"requests", "urllib", "aiohttp", "http", "websockets", "subprocess"}:
                found.add((path.name, "import"))
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "httpx"
                    and node.attr[0].islower()) or (isinstance(node, ast.Attribute) and node.attr.endswith("Client")
                                                     and isinstance(node.value, ast.Name) and node.value.id == "httpx"):
                found.add((path.name, f"httpx.{node.attr}"))
    assert found == {("ha.py", "httpx.get"), ("ha.py", "httpx.post"), ("privacy_gateway.py", "httpx.post")}


@pytest.mark.parametrize("value, on", [
    (None, False), ("", False), ("0", False), ("false", False), (" No ", False), ("off", False),
    ("1", True), ("true", True), ("yes", True), ("On", True), ("ture", True), ("only", True),
])
def test_a_typo_does_not_start_sending(value, on):
    assert config.is_yes(value) is on


def test_the_real_house_does_not_run_on_it(wire, monkeypatch):
    """The poller would tell the cloud that a message is done."""
    monkeypatch.setattr(config, "SIMULATED", False)
    for start in (run_all.main, poller.cycle, setup_ha.main):
        monkeypatch.setattr("sys.argv", ["x"])
        with pytest.raises(SystemExit, match="SAVE_ONLY is on"):
            start()
    assert wire.changes == [] and not poller.db.called


@pytest.fixture()
def no_cloud(monkeypatch):
    """A Wednesday, at home and in the simulated house, and no way to the cloud."""
    clock = MagicMock(wraps=datetime)
    clock.now.side_effect = lambda tz=None: datetime(2027, 3, 3, 9, 0, tzinfo=tz or POLICY.tz)
    monkeypatch.setattr(ahead, "datetime", clock)
    monkeypatch.setattr(ha_sim, "datetime", clock)

    def never(*a, **kw):
        raise AssertionError("one look must not open the cloud")
    for module, name in ((stores, "db"), (look.snapshot_mirror, "db"), (poller, "db"), (events, "emit"), (events, "make_sink")):
        monkeypatch.setattr(module, name, never)


def test_one_look_reads_and_saves(wire, no_cloud, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "SAVE_ONLY", False)     # it turns this on by itself
    outcome = look.main()
    assert config.SAVE_ONLY and wire.changes == []
    entities, events_ = len(json.loads(_only(tmp_path, "snapshot"))["entities"]), len(ha_sim.CALENDAR)
    assert outcome["what the cloud would get"].startswith(f"{entities} entities, {events_} calendar events")
    assert outcome["the message about tomorrow"] == "3 lines saved"
    assert outcome["the calendar and the approval helper"] == "both there"
    scrub.assert_clean(_only(tmp_path, "snapshot"), TMAP)
    (row,) = _saved(tmp_path)
    assert row["call"] == f"notify.{config.NOTIFY_SERVICE}" and "No school tomorrow" in row["data"]["message"]
    asked = _only(tmp_path, "requests").splitlines()
    assert "GET /api/states/person.alex" in asked
    assert [r.partition("/api/")[2] for r in asked] == [p for _, p in wire.sent]
    shown = capsys.readouterr().out.lower()
    assert "nothing was sent" in shown and not [n for n in ("alex", "riley", "maplewood") if n in shown]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["saved"]      # and no notes about having told anybody


def _only(tmp_path, kind):
    (path,) = (tmp_path / "saved").glob(f"{kind}-*")
    return path.read_text(encoding="utf-8")


def test_one_look_goes_on_when_a_part_fails(wire, no_cloud, monkeypatch, tmp_path):
    monkeypatch.setattr(privacy_gateway, "detect_pii", MagicMock(side_effect=RuntimeError("Riley's model is down")))
    outcome = look.main()
    assert outcome["what the cloud would get"] == "failed: RuntimeError"
    assert outcome["the message about tomorrow"] == "3 lines saved"
    assert not list((tmp_path / "saved").glob("snapshot-*"))


def test_one_look_without_an_ahead_file(wire, no_cloud, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "AHEAD_PATH", tmp_path / "none.yaml")
    assert look.main()["the message about tomorrow"] == "off, there is no ahead file"
    assert _saved(tmp_path) == []
