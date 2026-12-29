"""With SAVE_ONLY on, Home Assistant is read and nothing at home changes. Runs
against the simulated Home Assistant over its real REST surface."""

import ast
import json
import os
import subprocess
import sys
import textwrap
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
        client, self.sent, self.answer, self.broken = TestClient(ha_sim.app), [], None, ""

        def through(method):
            def call(url, **kw):
                assert url.startswith(config.HA_URL + "/api/")
                path = url.removeprefix(config.HA_URL + "/api/")
                self.sent.append((method, path))
                assert kw.pop("headers")["Authorization"] == f"Bearer {config.HA_TOKEN}" and kw.pop("timeout")
                if self.answer and path.startswith(self.broken):
                    return httpx.Response(self.answer, request=httpx.Request(method, url))
                if path.startswith("calendars/") and path.partition("/")[2] not in ha_sim.STATES:
                    return httpx.Response(400, request=httpx.Request(method, url))      # as the real one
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
        ("HA_URL", "http://home.example"), ("HA_TOKEN", "test"),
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
    monkeypatch.setattr(mail_guard, "held_notice", lambda older_than_s=0: ("One email was held.", []))
    today = date(2027, 3, 3)
    item = {"about": ["[[P_KID1]]"], "topic": "school", "text": "Your slip is due.", "to_do": True, "due": "2027-03-04"}
    for i, doc in enumerate((
        _action("media_pause", "media_player.family_tv"),
        _action("calendar_create_event", "calendar.hearthbeat_family", title="[hearthbeat] Move dinner",
                start_iso="2027-03-04T17:00:00", end_iso="2027-03-04T18:00:00"),
        _action("send_briefing", "[[P_DAD]]", message="[[P_KID1]] has a slip due."),
    )):
        poller._execute(f"x{i}", {**doc, "run_id": "2027-03-03", "items": [item]}, TMAP)
    poller.db().collection().where().get.return_value = [MagicMock(
        id="s", to_dict=lambda: {"message": "Dinner at 7?", "target": "[[P_GRANDMA]]"})]
    poller.db().collection().document().get.return_value.to_dict = lambda: {
        **_action("notify_family_member", "[[P_GRANDMA]]", message="Dinner at 7?"), "run_id": "2027-03-03"}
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
    saved = [(s["call"], s["data"]) for s in _saved(tmp_path)]
    (tmp_path / "todo.json").unlink()
    monkeypatch.setattr(ha_sim, "TODO", [])
    monkeypatch.setattr(config, "SAVE_ONLY", False)
    monkeypatch.setattr(config, "AHEAD_STATE_PATH", tmp_path / "other.json")
    monkeypatch.setattr(config, "OUTBOX_PATH", tmp_path / "other-outbox.json")
    _everything_that_sends(monkeypatch)
    arrived = [(f"{c['domain']}.{c['service']}", c["data"]) for c in ha_sim.SERVICE_LOG]
    arrived = [(call, data) for call, data in arrived if f"services/{call.replace('.', '/')}" not in READS]
    assert len(arrived) == len(wire.changes)

    def messages(rows):         # the Done buttons need an entry on the real list, so they are not compared
        return [(call, data["title"], data["message"]) for call, data in rows if call.startswith("notify.")]
    assert messages(arrived) == messages(saved) and len(messages(saved)) >= 10
    assert {call for call, _ in arrived} == {call for call, _ in saved}


def test_what_is_saved_is_what_would_have_been_sent(wire, tmp_path):
    (tmp_path / "saved").mkdir()
    old = tmp_path / "saved" / f"messages-{date.today()}.jsonl"
    old.touch()
    old.chmod(0o644)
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
    ("PUT", "services/todo/get_items"), ("DELETE", "states/light.den"), ("POST", "config/automation/config/x"),
])
def test_the_way_out_is_closed_to_everything_but_reads(wire, method, path):
    with pytest.raises(ha.SaveOnlyError):
        ha._request(method, path, 5)
    assert wire.sent == []


def test_an_automation_is_installed_only_when_it_is_off(wire, monkeypatch):
    with pytest.raises(ha.SaveOnlyError):
        setup_ha.install_bridge()
    assert wire.sent == []
    monkeypatch.setattr(config, "SAVE_ONLY", False)
    monkeypatch.setattr(ha.httpx, "post", post := MagicMock())
    setup_ha.install_bridge()
    assert post.call_args.args[0].endswith(f"/api/config/automation/config/{setup_ha.AUTOMATION_ID}")
    assert post.call_args.kwargs["json"] == setup_ha.AUTOMATION
    with pytest.raises(KeyError):               # and not sent as a POST
        ha._request("DELETE", "states/light.den", 5)
    assert post.call_count == 1


def test_reads_still_work(wire):
    assert ha.get_states() and ha.get_state("weather.home")
    assert ha.get_calendar_events("calendar.hearthbeat_family", "a", "b")
    assert ha.get_forecast("weather.home", "daily") and ha.get_todo_items("todo.hearthbeat") == []


def test_only_these_files_can_open_a_connection():
    """A new way out has to be added here, and then somebody thinks about this switch."""
    risky = {"httpx", "socket", "smtplib", "ssl", "asyncio", "subprocess", "http", "urllib", "requests", "aiohttp",
             "websockets", "google", "importlib", "ctypes"}
    imports, httpx_calls = set(), set()
    for path in (ROOT / "house").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imports |= {(path.name, a.name + (f" as {a.asname}" if a.asname else "")) for a in node.names
                            if a.name.split(".")[0] in risky}
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in risky:
                imports.add((path.name, node.module))
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "httpx":
                if not (node.attr.endswith(("Error", "Timeout")) or node.attr in ("Response", "UnsupportedProtocol", "URL")):
                    httpx_calls.add((path.name, node.attr))
    assert httpx_calls == {("ha.py", "get"), ("ha.py", "post"), ("privacy_gateway.py", "post"),
                           ("mailboxes.py", "get"), ("mailboxes.py", "post")}     # its own test says where they go
    assert imports == {
        *((name, "httpx") for name in ("ha.py", "privacy_gateway.py", "mailboxes.py")),
        ("mailboxes.py", "urllib.parse"), ("mailboxes.py", "http.server"),      # the second: for one answer while signing in
        ("board.py", "subprocess"),                                             # ffmpeg, for a photo on this machine
        ("privacy_gateway.py", "socket"),                                                           # to look a name up
        *((name, "httpx") for name in ("action_poller.py", "ahead.py", "family.py", "look.py", "todo.py", "wall_calendar.py")),     # its errors only
        *((name, "google.cloud") for name in ("action_poller.py", "email_ingest.py", "snapshot_mirror.py")),
        *(("privacy_gateway.py", f"google.adk.{m}") for m in ("agents", "models.lite_llm", "tools")),
    }


@pytest.mark.parametrize("value, on", [
    (None, False), ("", False), ("0", False), ("false", False), (" No ", False), ("off", False),
    ("1", True), ("true", True), ("yes", True), ("On", True), ("ture", True), ("only", True),
])
def test_a_typo_does_not_start_sending(value, on):
    assert config.is_yes(value) is on


@pytest.mark.parametrize("setting, on", [("1", "True"), ("ture", "True"), ("0", "False"), (None, "False")])
def test_the_setting_reaches_the_switch(setting, on):
    env = {k: v for k, v in os.environ.items() if k not in ("SAVE_ONLY", "SAVED_DIR")} | {"SAVED_DIR": ""}
    env |= {"SAVE_ONLY": setting} if setting else {}
    shown = subprocess.run(
        [sys.executable, "-c", "import dotenv; dotenv.load_dotenv = lambda *a: None\n"     # not this machine's settings
         "from house import config; print(config.SAVE_ONLY, config.SAVED_DIR.name)"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=True).stdout
    assert shown.split() == [on, "saved"]


def test_the_real_house_does_not_run_on_it(wire, monkeypatch):
    """The poller would tell the cloud that a message is done."""
    monkeypatch.setattr(config, "SIMULATED", False)
    for start in (run_all.main, poller.main, poller.cycle, setup_ha.main):
        monkeypatch.setattr("sys.argv", ["x"])
        with pytest.raises(SystemExit, match="SAVE_ONLY is on"):
            start()
    assert wire.changes == [] and not poller.db.called


@pytest.mark.parametrize("value, says", [("", "HA_TOKEN is not set"), ("op://a/b/c", "HA_TOKEN is a 1Password reference")])
def test_the_house_says_why_it_cannot_sign_in(wire, monkeypatch, value, says):
    monkeypatch.setattr(config, "SAVE_ONLY", False)
    monkeypatch.setattr(config, "HA_TOKEN", value)
    for start in (run_all.main, poller.main):
        with pytest.raises(SystemExit, match=says) as stop:
            start()
        assert "a/b/c" not in str(stop.value)
    assert wire.sent == []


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


SNAP, TOMORROW = "what the cloud would get", "the message about tomorrow"


def _only(tmp_path, kind):
    (path,) = (tmp_path / "saved").glob(f"{kind}-*")
    assert os.name != "posix" or path.stat().st_mode & 0o077 == 0
    return path.read_text(encoding="utf-8")


def test_one_look_reads_and_saves(wire, no_cloud, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "SAVE_ONLY", False)     # it turns this on by itself
    monkeypatch.setattr(config, "NOTIFY_SERVICE", "mobile_app_alexs_pixel")
    monkeypatch.setattr(config, "CALENDAR_ENTITY", "calendar.hartwell_family")
    ha_sim.STATES["calendar.hartwell_family"] = {"entity_id": "calendar.hartwell_family", "state": "on", "attributes": {}}
    outcome = look.main()
    assert config.SAVE_ONLY and wire.changes == []
    snap = json.loads(_only(tmp_path, "snapshot"))
    assert outcome[SNAP].startswith(f"{len(snap['entities'])} entities, {len(ha_sim.CALENDAR)} calendar events")
    assert outcome[TOMORROW] == "3 lines saved"
    assert outcome["the Hearthbeat calendar"] == outcome["the approval helper"] == "there"
    scrub.assert_clean(_only(tmp_path, "snapshot"), TMAP)
    (row,) = _saved(tmp_path)
    assert row["call"] == "notify.mobile_app_alexs_pixel" and "No school tomorrow" in row["data"]["message"]
    asked = _only(tmp_path, "requests").splitlines()
    assert "GET /api/states/person.alex" in asked
    assert [r.partition("/api/")[2] for r in asked] == [p for _, p in wire.sent]
    shown = "\n".join(x for x in capsys.readouterr().out.lower().splitlines() if not x.startswith("[ha-sim]"))
    assert "nothing was sent" in shown and not [n for n in ("alex", "riley", "maplewood", "hartwell") if n in shown]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["saved"]      # and no notes about having told anybody


def test_one_look_at_a_house_that_is_not_set_up_yet(wire, no_cloud, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "AHEAD_PATH", tmp_path / "none.yaml")
    del ha_sim.STATES[config.CALENDAR_ENTITY], ha_sim.STATES[config.APPROVAL_HELPER]
    outcome = look.main()
    assert "0 calendar events" in outcome[SNAP] and outcome[TOMORROW] == "off, no ahead file with tonight_at"
    assert outcome["the Hearthbeat calendar"] == outcome["the approval helper"] == "not there"
    assert not list((tmp_path / "saved").glob("messages-*"))
    with pytest.raises(httpx.HTTPStatusError):          # the mirror itself keeps the last good snapshot
        look.snapshot_mirror.build_snapshot()


@pytest.mark.parametrize("line, says", [
    ("", "off, no ahead file with tonight_at"), ('tonight_at: "9:00"', "failed: ValueError")])
def test_one_look_says_no_more_than_the_evening_would(wire, no_cloud, monkeypatch, tmp_path, line, says):
    text = config.AHEAD_PATH.read_text(encoding="utf-8")
    (tmp_path / "ahead.yaml").write_text(
        "\n".join(x for x in text.splitlines() if not x.startswith("tonight_at")) + f"\n{line}\n", encoding="utf-8")
    monkeypatch.setattr(config, "AHEAD_PATH", tmp_path / "ahead.yaml")
    assert look.main()[TOMORROW] == says
    assert not list((tmp_path / "saved").glob("messages-*"))


def test_one_look_goes_on_when_the_local_model_is_down(wire, no_cloud, monkeypatch, tmp_path):
    down = httpx.ConnectError("Riley", request=httpx.Request("POST", "http://model.example/v1"))
    monkeypatch.setattr(privacy_gateway, "detect_pii", MagicMock(side_effect=down))
    outcome = look.main()
    assert outcome[SNAP] == "failed: ConnectError from the local model"
    assert outcome[TOMORROW] == "3 lines saved" and not list((tmp_path / "saved").glob("snapshot-*"))


@pytest.mark.parametrize("broken, snapshot", [
    ("calendars/calendar.hearthbeat_family", "failed: HTTPStatusError 500 from Home Assistant"),
    ("services/weather/", "3 entities, "),              # the weather is left out, as on any evening
])
def test_one_look_goes_on_when_home_assistant_fails_halfway(wire, no_cloud, tmp_path, broken, snapshot):
    wire.answer, wire.broken = 500, broken
    outcome = look.main()
    assert outcome[SNAP].startswith(snapshot) and outcome[TOMORROW] == "3 lines saved"
    assert broken in _only(tmp_path, "requests")


@pytest.mark.parametrize("answer, code", [(None, 0), (500, 1)])
def test_one_look_says_in_its_exit_code_that_a_part_failed(wire, no_cloud, answer, code):
    wire.answer, wire.broken = answer, "calendars/calendar.hearthbeat_family"
    source = (ROOT / "house" / "look.py").read_text(encoding="utf-8").partition('if __name__ == "__main__":')[2]
    with pytest.raises(SystemExit) as stop:
        exec(textwrap.dedent(source), vars(look))
    assert int(stop.value.code) == code


def test_two_looks_in_a_row_do_not_share_a_file(wire, no_cloud, tmp_path):
    look.main(), look.main()
    snapshots = list((tmp_path / "saved").glob("snapshot-*"))
    assert len(snapshots) == 2 and all(json.loads(p.read_text(encoding="utf-8")) for p in snapshots)


def test_one_look_tries_a_wrong_token_once(wire, no_cloud, tmp_path):
    wire.answer = 401
    with pytest.raises(SystemExit, match="HTTPStatusError 401 from Home Assistant"):
        look.main()
    assert len(wire.sent) == 1 and not (tmp_path / "saved").exists()


@pytest.mark.parametrize("name, value, says", [
    ("HA_TOKEN", "", "HA_TOKEN is not set"), ("HA_URL", "op://a/b/c", "HA_URL is a 1Password reference"),
    ("TOKEN_MAP_PATH", ROOT / "none.json", "token map none.json")])
def test_one_look_stops_before_it_asks_anything(wire, no_cloud, monkeypatch, name, value, says):
    monkeypatch.setattr(config, name, value)
    with pytest.raises(SystemExit, match=says):
        look.main()
    assert wire.sent == []


@pytest.mark.parametrize("program", ["snapshot_mirror", "email_ingest", "run_all", "action_poller"])
def test_nothing_that_uploads_starts_while_it_is_on(wire, no_cloud, monkeypatch, program):
    import importlib
    module = importlib.import_module(f"house.{program}")
    monkeypatch.setattr(config, "SIMULATED", False)
    with pytest.raises(SystemExit, match="SAVE_ONLY is on"):
        module.main()
    assert wire.sent == []


def test_the_steps_that_upload_refuse_as_well(wire, no_cloud, monkeypatch, tmp_path):
    from house import email_ingest, snapshot_mirror
    monkeypatch.setattr(config, "SIMULATED", False)
    (tmp_path / "m.eml").write_text("Subject: x\n\nx")
    for step in (snapshot_mirror.mirror_once, lambda: email_ingest.ingest_file(tmp_path / "m.eml")):
        with pytest.raises(SystemExit, match="SAVE_ONLY is on"):
            step()
    assert wire.sent == []


def test_the_setup_adds_made_up_events_only_when_asked(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "SAVE_ONLY", False)
    monkeypatch.setattr(config, "TOKEN_MAP_PATH", ROOT / "fixtures" / "token_map.fixture.json")
    monkeypatch.setattr(setup_ha, "verify", lambda: True)
    monkeypatch.setattr(setup_ha, "install_bridge", lambda: None)
    monkeypatch.setattr(ha, "call_service", lambda *a: calls.append(a))
    for argv, events_added in ((["x"], 0), (["x", "--demo"], 2)):
        monkeypatch.setattr(sys, "argv", argv)
        setup_ha.main()
        assert len(calls) == events_added


def test_one_look_works_with_the_wrong_list_and_says_so(wire, no_cloud, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MADE_UP_FAMILY", False)
    says = look.main()[SNAP]
    assert says.startswith("3 entities, 3 calendar events") and "In real use: the name list is the made-up family's" in says
    assert list((tmp_path / "saved").glob("snapshot-*"))
