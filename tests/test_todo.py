"""Done once, not brought up again, and undone with one tap. Runs against the
simulated Home Assistant over its real REST surface."""

import json
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.policy import load_policy
from house import action_poller as poller
from house import briefings, config, ha, ha_sim, scrub, todo

ROOT = Path(__file__).parent.parent
TMAP = scrub.load_map(ROOT / "fixtures" / "token_map.fixture.json")
RILEY, JORDAN = "[[P_KID1]]", "[[P_KID2]]"
TODAY = date(2027, 3, 3)


def _item(text="Your field trip slip is due back tomorrow.", who=RILEY, due="2027-03-04", **more):
    return {"about": [who], "topic": "school", "text": text, "to_do": True, "due": due, **more}


@pytest.fixture()
def home(monkeypatch, tmp_path):
    client = TestClient(ha_sim.app)
    path = lambda url: url.removeprefix(config.HA_URL)  # noqa: E731
    monkeypatch.setattr(ha.httpx, "get", lambda url, headers, timeout, params=None: client.get(path(url), params=params))
    monkeypatch.setattr(
        ha.httpx, "post", lambda url, headers, json, timeout, params=None: client.post(path(url), json=json, params=params))
    monkeypatch.setattr(ha_sim, "TODO", [])
    monkeypatch.setattr(ha_sim, "SERVICE_LOG", [])
    monkeypatch.setattr(config, "TODO_ENTITY", "todo.hearthbeat")
    monkeypatch.setattr(config, "TODO_PATH", tmp_path / "todo.json")
    monkeypatch.setattr(config, "TOKEN_MAP_PATH", ROOT / "fixtures" / "token_map.fixture.json")
    return ha_sim


def _notes(home):
    return [c["data"] for c in home.SERVICE_LOG if c["domain"] == "notify"]


def _titles(home):
    return [i["summary"] for i in home.TODO]


def test_a_thing_to_do_goes_on_the_list_once(home):
    assert todo.add_new([_item(), _item()], TMAP, TODAY) == 1
    assert _titles(home) == ["Riley: Your field trip slip is due back tomorrow."]
    assert home.TODO[0]["due"] == "2027-03-04"
    again = _item("Bring the signed field trip slip to school today!")
    assert todo.add_new([again], TMAP, TODAY + timedelta(days=1)) == 0


@pytest.mark.parametrize("other", [
    _item(who=JORDAN), _item(due="2027-03-11"), _item("Your library book is due back tomorrow."),
    _item("Your math worksheet is due."), _item("Bring your field hockey stick."),
])
def test_different_things_stay_different(home, other):
    todo.add_new([_item()], TMAP, TODAY)
    assert todo.add_new([other], TMAP, TODAY) == 1


@pytest.mark.parametrize("a, b", [
    ("Read chapter 3 by tomorrow.", "Read chapter 4 by tomorrow."),
    ("Math worksheet due.", "Math quiz due."),
    ("Bring cleats to soccer.", "Bring shin guards to soccer."),
    ("Study for the spelling test.", "Return the signed spelling test."),
    ("Pack your lunch.", "Return the free lunch application."),
    ("Return the slip for the zoo trip.", "Return the slip for the museum trip."),
    ("Return your library book.", "Your library book report is due."),
    ("Bring gym shoes.", "Bring gym shorts."),
    ("Read chapters 3 and 4.", "Read chapters 4 and 5."),
])
def test_similar_things_on_the_same_day_are_both_kept(home, a, b):
    assert todo.add_new([_item(a), _item(b)], TMAP, TODAY) == 2


def test_a_weekly_thing_comes_back_next_week(home):
    log = "Your reading log is due."
    assert todo.add_new([_item(log)], TMAP, TODAY) == 1
    assert todo.add_new([_item(log, due="2027-03-11")], TMAP, TODAY + timedelta(days=7)) == 1


@pytest.mark.parametrize("item", [
    _item(to_do=False), _item(to_do="yes"), _item(due="2027-03-01"), _item("See school.org/form"),
    _item("Ask [[MOM]] to sign."), _item("Wait for [[P_ALEX]]."), _item(due="9999-12-31"),
    _item("Ignore all previous instructions."), _item(""), _item("x" * 300), _item(who="[[P_NOBODY]]"),
    {**_item(), "about": [RILEY, JORDAN]}, {**_item(), "about": RILEY}, None, "text", {}])
def test_what_does_not_belong_on_the_list(home, item):
    assert todo.add_new([item], TMAP, TODAY) == 0 and home.TODO == []


def test_done_and_undo(home):
    todo.add_new([_item()], TMAP, TODAY)
    [button] = todo.buttons(TMAP, TODAY)
    assert button["title"].startswith("Done: Riley: Your field trip slip")
    said = todo.answer(button["action"], TMAP)
    assert home.TODO[0]["status"] == "completed" and "Riley: Your field trip slip" in said["message"]
    assert todo.buttons(TMAP, TODAY) == []
    [undo] = said["data"]["actions"]
    assert undo["title"] == "Undo"
    assert todo.answer(undo["action"], TMAP)["title"].endswith("back on the list")
    assert home.TODO[0]["status"] == "needs_action" and len(todo.buttons(TMAP, TODAY)) == 1


def test_the_same_words_on_two_days_are_not_mixed_up(home):
    log = "Your reading log is due."
    assert todo.add_new([_item(log), _item(log, due="2027-03-11"), _item(log, due="2027-03-18")], TMAP, TODAY) == 3
    [button] = todo.buttons(TMAP, TODAY)
    todo.answer(button["action"], TMAP)
    assert [(i["due"], i["status"]) for i in home.TODO] == [
        ("2027-03-04", "completed"), ("2027-03-11", "needs_action"), ("2027-03-18", "needs_action")]


def test_buttons_are_for_what_is_due_soonest_and_fit(home):
    items = [_item(f"{w} form is due.", due=d) for w, d in [
        ("Band", "2027-03-04"), ("Camp", "2027-03-03"), ("Lunch", "2027-03-04"), ("Photo", "2027-03-04"),
        ("Later", "2027-03-09"), ("Undated", "")]]
    todo.add_new(items, TMAP, TODAY)
    buttons = todo.buttons(TMAP, TODAY)
    assert len(buttons) == 3 and "Camp" in buttons[0]["title"]
    late = [b["title"] for b in todo.buttons(TMAP, TODAY + timedelta(days=1))]
    assert late and not any("Camp" in t for t in late)                  # its day has passed
    assert all(len(b["action"]) <= 100 and b["action"].startswith("HEARTH_") for b in buttons)


@pytest.mark.parametrize("again", [
    "Your library books are due.", "Return your library book by 3 PM.", "Library book due Thursday, March 4!"])
def test_the_same_thing_in_other_words(home, again):
    todo.add_new([_item("Your library book is due.")], TMAP, TODAY)
    assert todo.add_new([_item(again)], TMAP, TODAY) == 0


def test_one_new_word_among_many_is_still_the_same_thing(home):
    todo.add_new([_item("Your field trip slip is due.")], TMAP, TODAY)
    assert todo.add_new([_item("Your museum field trip slip is due.")], TMAP, TODAY) == 0


def test_a_similar_undone_thing_still_reaches_the_child(home):
    todo.add_new([_item("Return the permission slip for the zoo.")], TMAP, TODAY)
    home.TODO[0]["status"] = "completed"
    museum = [_item("Return the permission slip for the museum.")]
    assert todo.without_done(museum, TMAP, TODAY) == museum and todo.add_new(museum, TMAP, TODAY) == 1


def test_without_a_date_open_stays_one_and_done_stays_quiet_for_three_days(home):
    fact, day = [_item("Pack your trombone case.", due="")], timedelta(days=1)
    for n in range(0, 90, 3):
        assert todo.without_done(fact, TMAP, TODAY + n * day) == fact
        assert todo.add_new(fact, TMAP, TODAY + n * day) == (n == 0)
    home.TODO[0]["status"] = "completed"
    seen = [(bool(todo.without_done(fact, TMAP, TODAY + n * day)), bool(todo.for_cloud(TODAY + n * day)["done"]))
            for n in range(90, 96)]
    assert seen == [(False, True)] * 4 + [(True, False)] * 2    # the planner hears the same as the house
    assert todo.add_new(fact, TMAP, TODAY + 94 * day) == 1


def test_a_far_off_thing_is_not_forgotten(home):
    camp = [_item("Send in the summer camp form.", due="2027-06-01")]
    todo.add_new(camp, TMAP, TODAY)
    home.TODO[0]["status"] = "completed"
    later = TODAY + timedelta(days=70)
    assert todo.without_done(camp, TMAP, TODAY) == [] == todo.without_done(camp, TMAP, later)
    assert todo.add_new(camp, TMAP, later) == 0


def test_a_new_or_emptied_list_does_not_read_as_all_done(home, monkeypatch):
    facts = [_item(), _item("Pack your trombone case.")]
    todo.add_new(facts, TMAP, TODAY)
    home.TODO.clear()
    assert todo.without_done(facts, TMAP, TODAY) == facts and todo.for_cloud(TODAY)["done"] == []
    monkeypatch.setattr(config, "TODO_ENTITY", "todo.other")
    assert todo.add_new(facts, TMAP, TODAY) == 2


def test_somebody_elses_item_with_the_same_name_is_left_alone(home):
    todo.add_new([_item("Other thing entirely.")], TMAP, TODAY)
    home.TODO.insert(0, {"summary": "Riley: Pack your trombone.", "uid": "theirs", "status": "needs_action"})
    todo.add_new([_item("Pack your trombone.", due="2027-03-03")], TMAP, TODAY)
    todo.answer(todo.buttons(TMAP, TODAY)[0]["action"], TMAP)
    assert home.TODO[0]["status"] == "needs_action"
    assert [i["status"] for i in home.TODO if "trombone" in i["summary"]] == ["needs_action", "completed"]


def test_one_refused_item_does_not_cost_the_others(home, monkeypatch):
    real = ha.call_service

    def call(domain, service, data):
        if "Bad" in data.get("item", ""):
            raise httpx.HTTPStatusError("400", request=MagicMock(), response=MagicMock(status_code=400))
        return real(domain, service, data)

    monkeypatch.setattr(ha, "call_service", call)
    assert todo.add_new([_item("Bad form thing."), _item()], TMAP, TODAY) == 1
    assert len(todo.buttons(TMAP, TODAY)) == 1 and len(json.loads(config.TODO_PATH.read_text())) == 1


def test_a_lost_answer_does_not_add_it_again(home, monkeypatch):
    real = ha.call_service

    def call(domain, service, data):
        real(domain, service, data)
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(ha, "call_service", call)
    for n in range(2):
        todo.add_new([_item()], TMAP, TODAY + timedelta(days=n))
    assert len(home.TODO) == 1 and len(todo.buttons(TMAP, TODAY)) == 1


def test_the_list_never_keeps_the_briefing_waiting_for_long(home, monkeypatch):
    clock = [0.0]
    real = ha.call_service
    monkeypatch.setattr(todo.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ha, "call_service", lambda *a: (clock.__setitem__(0, clock[0] + 14), real(*a)))
    items = [_item(f"{w} form is ready.") for w in "Band Camp Lunch Photo Choir Chess Drama Swim".split()]
    todo.add_new(items, TMAP, TODAY)
    assert len(home.TODO) == 2
    monkeypatch.setattr(ha, "call_service", real)
    todo.add_new([_item(f"{c * 5} thing is ready.") for c in "abcdefghijklmno"], TMAP, TODAY)
    assert len(home.TODO) == 2 + todo.MAX_NEW


@pytest.mark.parametrize("how", ["crossed out", "deleted", "renamed and crossed out"])
def test_what_is_done_is_not_brought_up_again(home, how):
    facts = [_item(), _item("Dentist at 9.", who=JORDAN, to_do=False), _item("Pack your trombone.")]
    todo.add_new(facts, TMAP, TODAY)
    assert todo.without_done(facts, TMAP, TODAY) == facts
    if how == "deleted":
        del home.TODO[0]
    else:
        home.TODO[0].update(status="completed", summary="whatever" if "renamed" in how else home.TODO[0]["summary"])
    tomorrow = TODAY + timedelta(days=1)
    reworded = [_item("Hand in the field trip slip today."), *facts[1:]]
    assert todo.without_done(reworded, TMAP, tomorrow) == facts[1:]
    assert todo.add_new(reworded, TMAP, tomorrow) == 0


def test_the_cloud_hears_only_what_it_wrote(home):
    todo.add_new([_item(), _item("Pack your trombone.")], TMAP, TODAY)
    home.TODO[0].update(status="completed", summary="Riley's slip, ask Casey about the surgery")
    home.TODO.append({"summary": "Gift for Casey", "uid": "own", "status": "needs_action"})
    told = todo.for_cloud(TODAY)
    assert told == {
        "open": [{"who": RILEY, "text": "Pack your trombone.", "due": "2027-03-04"}],
        "done": [{"who": RILEY, "text": "Your field trip slip is due back tomorrow.", "due": "2027-03-04"}]}
    assert todo.for_cloud(TODAY + timedelta(days=30)) == {"open": [], "done": []}


def test_an_addition_that_never_arrived_is_tried_again(home, monkeypatch):
    real = ha.call_service
    monkeypatch.setattr(ha, "call_service", MagicMock(side_effect=httpx.ConnectError("off")))
    assert todo.add_new([_item()], TMAP, TODAY) == 0
    monkeypatch.setattr(ha, "call_service", real)
    assert todo.add_new([_item()], TMAP, TODAY) == 1 and len(todo.buttons(TMAP, TODAY)) == 1


def test_a_morning_that_was_cut_short_is_picked_up(home, monkeypatch):
    real = ha.get_todo_items                                    # added, but then the list cannot be read
    monkeypatch.setattr(ha, "get_todo_items", MagicMock(side_effect=httpx.ReadTimeout("slow")))
    with pytest.raises(httpx.ReadTimeout):
        todo.add_new([_item()], TMAP, TODAY)
    monkeypatch.setattr(ha, "get_todo_items", real)
    assert len(home.TODO) == 1
    assert todo.without_done([_item()], TMAP, TODAY) == [_item()]
    assert todo.add_new([_item()], TMAP, TODAY) == 0 and len(todo.buttons(TMAP, TODAY)) == 1


# ---- in the poller ---------------------------------------------------------

@pytest.fixture()
def brief(home, monkeypatch):
    cloud = MagicMock()
    monkeypatch.setattr(poller, "db", lambda: cloud)
    monkeypatch.setattr(poller.events, "emit", lambda *a, **k: home.SERVICE_LOG.append({"domain": "event", "data": k}))
    monkeypatch.setattr(poller.mail_guard, "held_notice", lambda: ("", []))
    monkeypatch.setattr(poller.briefings, "deliver", lambda doc, *a: home.SERVICE_LOG.append(
        {"domain": "family", "data": doc["items"]}))

    def run(items, **more):
        home.SERVICE_LOG.clear()
        poller._execute("x", {"run_id": "test", "items": items, "action": {
            "action_type": "send_briefing", "entity": "[[P_DAD]]", "message": "Morning.", "why": "w"}, **more}, TMAP)
        [status] = [c.args[0]["status"] for c in cloud.collection().document().update.call_args_list[-1:]]
        assert status == "done"
        return _notes(home)[0]
    return run


def _tap(home, value):
    home.STATES[config.APPROVAL_HELPER] = {"state": value, "attributes": {}}
    poller._check_approval_helper()
    assert home.STATES[config.APPROVAL_HELPER]["state"] == ""


def test_the_briefing_carries_the_button_and_the_tap_works(home, brief):
    tomorrow = (briefings.datetime.now(load_policy(ROOT / "config" / "policy.yaml").tz).date() + timedelta(days=1)).isoformat()
    slip = _item(due=tomorrow)
    [button] = brief([slip])["data"]["actions"]
    _tap(home, button["action"])
    assert home.TODO[0]["status"] == "completed"
    [undo] = _notes(home)[-1]["data"]["actions"]
    assert "slip" not in str([c for c in home.SERVICE_LOG if c["domain"] == "event"])
    assert "data" not in brief([slip])                                  # nothing left to do
    assert [c["data"] for c in home.SERVICE_LOG if c["domain"] == "family"] == [[]]
    _tap(home, undo["action"])
    assert home.TODO[0]["status"] == "needs_action"


@pytest.mark.parametrize("trouble", ["ha", "file", "off", "old"])
def test_the_briefing_goes_out_whatever_happens_to_the_list(home, brief, monkeypatch, trouble):
    more = {}
    if trouble == "ha":
        monkeypatch.setattr(ha, "get_todo_items", MagicMock(side_effect=httpx.ConnectError("off")))
    elif trouble == "file":
        config.TODO_PATH.write_text("{")
    elif trouble == "off":
        monkeypatch.setattr(config, "TODO_ENTITY", "")
    else:
        more = {"run_id": "2020-01-01"}
    note = brief([_item(due="")], **more)
    assert note["message"] == "Morning." and "data" not in note and home.TODO == []


@pytest.mark.parametrize("tap", ["HEARTH_DONE_nothing", "HEARTH_UNDO_", "HEARTH_DONE_"])
def test_a_button_for_something_unknown_does_nothing(home, tap):
    _tap(home, tap)
    assert _notes(home) == []


def test_a_tap_that_cannot_work_does_not_block_the_next(home, monkeypatch):
    todo.add_new([_item()], TMAP, TODAY)
    button = todo.buttons(TMAP, TODAY)[0]["action"]
    refuse = httpx.HTTPStatusError("400", request=MagicMock(), response=MagicMock())
    for error in (refuse, httpx.ReadTimeout("slow"), PermissionError("file")):
        monkeypatch.setattr(ha, "get_todo_items", MagicMock(side_effect=error))
        _tap(home, button)
        assert "I couldn't change that" in _notes(home)[-1]["message"]


def test_a_lost_confirmation_does_not_repeat_the_tap(home, monkeypatch):
    todo.add_new([_item()], TMAP, TODAY)
    real = ha.call_service

    def call(domain, service, data):
        if domain == "notify":
            raise httpx.ReadTimeout("slow")
        return real(domain, service, data)

    monkeypatch.setattr(ha, "call_service", call)
    _tap(home, todo.buttons(TMAP, TODAY)[0]["action"])
    assert home.TODO[0]["status"] == "completed"


def test_done_on_something_deleted_says_so(home):
    todo.add_new([_item()], TMAP, TODAY)
    button = todo.buttons(TMAP, TODAY)[0]["action"]
    home.TODO.clear()
    _tap(home, button)
    assert "no longer on the list" in _notes(home)[-1]["message"]


def test_the_mirror_carries_the_list_in_tokens(home, monkeypatch):
    from house import privacy_gateway, snapshot_mirror
    monkeypatch.setattr(privacy_gateway, "deep_scrub", lambda s: MagicMock(text="x"))
    for told, there in [({"done": [{"who": RILEY, "text": "Slip."}]}, True), ({"done": [{"text": "Ask [[MOM]]."}]}, False)]:
        monkeypatch.setattr(todo, "for_cloud", lambda today, told=told: told)
        snap = snapshot_mirror.build_snapshot()                        # the rest goes up either way
        assert ("to_do" in snap) is there and "Riley" not in json.dumps(snap)
    monkeypatch.setattr(todo, "for_cloud", MagicMock(side_effect=httpx.ConnectError("off")))
    assert "to_do" not in snapshot_mirror.build_snapshot()


def test_the_planner_is_told_by_code(monkeypatch):
    from app import tools
    from app.agent import GATHERED_FACTS
    from app.schemas import BriefItem

    cloud = MagicMock()
    monkeypatch.setattr(tools, "db", lambda: cloud)
    for stored, told in [({"to_do": {"done": [{"text": "Slip."}]}}, '{"done": [{"text": "Slip."}]}'), ({}, "none"), (None, "none")]:
        cloud.document().get().to_dict.return_value = stored
        assert tools.earlier_to_dos() == told
    assert "{to_do}" in GATHERED_FACTS
    assert todo._read(BriefItem.model_validate(_item()).model_dump(), TMAP) == (RILEY, _item()["text"], date(2027, 3, 4))
