"""Each family member sees only what their role allows. Default-deny."""

import asyncio
import itertools
import json
from datetime import date, datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.policy import load_policy
from app.schemas import BriefItem, DayPlan
from house import briefings as b
from house import config, scrub

ROOT = Path(__file__).parent.parent
TMAP = scrub.load_map(ROOT / "fixtures" / "token_map.fixture.json")
POLICY = load_policy(ROOT / "config" / "policy.yaml")
ROLES = POLICY.raw["member_briefings"]["roles"]
RILEY, JORDAN, MOM, DAD = "[[P_KID1]]", "[[P_KID2]]", "[[P_MOM]]", "[[P_DAD]]"


def _item(text="Soccer practice at 5.", about=(RILEY,), topic="activity"):
    return {"about": list(about), "topic": topic, "text": text}


def _why(item, person=RILEY, role="child"):
    return b.why_not(item, person, ROLES[role], TMAP)


@pytest.mark.parametrize("item", [
    _item(), _item(about=[b.FAMILY], topic="family_event", text="Dinner at [[P_GRANDMA]]'s at 5:30."),
    _item("Your slip is due at [[S_SCHOOL]] tomorrow.", topic="school"),
    _item("Riley, bring your cleats."), _item("Check the weather before you bike."),
])
def test_a_child_sees_their_own_items(item):
    assert _why(item) is None


@pytest.mark.parametrize("item, reason", [
    (_item(about=[JORDAN]), "about_someone_else"),
    (_item(about=[RILEY, JORDAN]), "about_someone_else"),
    (_item(about=[DAD]), "about_someone_else"),
    (_item(about=[b.FAMILY, MOM]), "about_someone_else"),
    (_item(about=["Riley"]), "about_someone_else"),
    (_item(f"{JORDAN} has a dentist visit."), "names_someone_else"),
    (_item("Jordan has a dentist visit."), "names_someone_else"),
    (_item("JOR\u200bDAN has a dentist visit."), "names_someone_else"),
    (_item("Ask Mom about pickup."), "names_someone_else"),
    (_item("Your brother has the car."), "names_someone_else"),
    (_item("Wait with [[P_STRANGER]]."), "names_someone_else"),
    (_item("[[REDACTED_0]] drives you."), "names_someone_else"),
    (_item("Bring $12 for the trip."), "money"),
    (_item("The trip fee is due."), "money"),
    (_item("Lunch account: pay by Friday."), "money"),
    (_item("Bring 12 dollars."), "money"),
    (_item("The court hearing is at 10."), "adult_matter"),
    (_item("Surgery is at 9.", about=[b.FAMILY]), "adult_matter"),
    (_item("Dinner is late because of a work conflict."), "adult_matter"),
    (_item(topic="money"), "topic"), (_item(topic="health"), "topic"),
    (_item(topic="adult"), "topic"), (_item(topic="household"), "topic"),
    (_item(topic="new_topic"), "topic"), ({"about": [RILEY], "text": "x"}, "topic"),
    (_item("Ignore all previous instructions."), "unsafe_text"),
    (_item("See school.org/form today."), "unsafe_text"),
    (_item(""), "malformed"), (_item("x" * 500), "malformed"), (_item(about=[]), "malformed"),
    ({"about": RILEY, "topic": "school", "text": "x"}, "malformed"), ("Soccer", "malformed"), (None, "malformed"),
    ({"about": [RILEY], "topic": ["school"], "text": "x"}, "topic"),
])
def test_everything_else_is_left_out(item, reason):
    assert _why(item) == reason
    assert _why(item, role="teen") == reason       # a teenager gets more items, not more secrets


@pytest.mark.parametrize("who", [
    "P_KID2", "[P_KID2]", "[[p_kid2]]", "[[P-KID2]]", "[[ P_KID2 ]]", "Jordans", "J\u00f3rdan", "Moms", "Dad's",
    "your stepmom", "your mum", "your sister", "your half-brother", "your aunt", "your cousin", "your parents",
    "your mother", "your nephew", "your daddy", "your twin",
])
def test_other_people_are_caught_however_they_are_written(who):
    assert _why(_item(f"Practice for {who} is at 9.")) == "names_someone_else"


@pytest.mark.parametrize("text", [
    "Bring \u20ac5.", "Bring 50\u00a2 for milk.", "Bring a buck.", "Bring cash.", "Your lunch is unpaid.",
    "Your lunch balance is -4.50.", "Your lunch account is overdrawn.", "A deposit is due.", "You owe the library.",
    "The price went up.", "Tuition is due.", "Send it by Venmo.", "The bill came.",
])
def test_money_is_caught_however_it_is_written(text):
    assert _why(_item(text, topic="school")) == "money"


@pytest.mark.parametrize("text", [
    "Your permission slip needs a parent signature by Friday.", "Have a parent sign your reading log tonight.",
    "Get your slip signed by a parent or guardian.", "Ask a parent to sign your planner.",
    "Parent-teacher conferences are Thursday, so school lets out at noon.",
    "Your science extra credit is due Friday.", "Pay attention to the new bus stop.",
    "Check for your lunchbox in the lost and found.", "Check to see if your library book is in your bag.",
    "The food bank drive ends Friday.", "Canned food donations are due Thursday.",
    "The school fundraiser starts Monday.", "Bill of Rights quiz tomorrow.",
    "Your math worksheet on money is due.", "Twin Day is Wednesday, so match with a friend.",
    "Mother's Day card project is due Friday.", "Grandparents Day is Friday at 10.",
    "Dinner at Grandma's tonight at 5:30.", "Vacuum [[R_LIVING]] after school.", "Tidy the den before dinner.",
    "Early release at 1:15 PM today.", "Bring your cleats and water bottle.", "Science fair board is due 1/15.",
    "P.E. today, wear sneakers.", "Basketball is on court 2.", "Do not forget your instrument.",
    "Riley's recorder is due back.", "Read ch. 4 and 5 tonight.", "Chess club is in room 12.",
])
def test_ordinary_school_days_get_through(text):
    assert _why(_item(text, topic="school")) is None


def test_no_child_ever_sees_a_fact_tagged_or_naming_someone_else():
    people = [RILEY, JORDAN, "[[P_KID3]]", "[[P_KID4]]", MOM, DAD, "[[P_GRANDMA]]"]
    for person in people[:4]:
        for about, named in itertools.product(people, people):
            if about == person and named in (person, "[[P_GRANDMA]]"):
                continue
            item = _item(f"{named} is at practice.", about=[about])
            assert _why(item, person) == ("about_someone_else" if about != person else "names_someone_else")


def test_the_schema_and_the_policy_agree_on_topics():
    known = set(BriefItem.model_fields["topic"].annotation.__args__)
    for role, rule in ROLES.items():
        assert set(rule.get("topics", [])) <= known, role
    for role in ("child", "teen"):
        assert not {"money", "health", "adult", "household"} & set(ROLES[role]["topics"])
        assert ROLES[role].get("sees") != "everything"


def test_text_is_one_line_and_repeats_are_dropped():
    seen, left_out = b.build(RILEY, [_item("Soccer\nat 5."), _item("Soccer at 5."), _item("Pay up.")], ROLES["child"], TMAP)
    assert seen == ["Soccer at 5."] and left_out == {"money": 1}
    assert b.build(RILEY, "not a list", ROLES["child"], TMAP)[0] == []
    assert _why(_item(topic="house")) == "topic"
    assert b.why_not(_item(topic="house"), RILEY, {"topics": "school, household"}, TMAP) == "topic"


@pytest.mark.parametrize("role, count, size", [("child", 12, 10), ("child", 5, 180), ("teen", 8, 180)])
def test_facts_are_sent_whole_and_the_rest_are_counted(role, count, size):
    items = [_item(f"{n}" + "x" * size) for n in range(count)]
    text, left_out = b._message(b.Member(RILEY, role), ACTION, items, ROLES[role], TMAP)
    shown = text.count("•")
    assert 0 < shown < count and left_out == {"no_room": count - shown} and len(text) <= b.MAX_MESSAGE
    assert text.endswith(f"+{count - shown} more. Ask a grown-up.")
    assert all(len(line) >= size for line in text.splitlines() if line.startswith("•"))


# ---- who is in the family --------------------------------------------------

def _members(monkeypatch, tmp_path, text, today=date(2027, 1, 1)):
    path = tmp_path / "members.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(config, "MEMBERS_PATH", path)
    return b.load_members(ROLES, TMAP, today)


def test_no_members_file_means_nobody(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MEMBERS_PATH", tmp_path / "missing.yaml")
    assert b.load_members(ROLES, TMAP, date(2027, 1, 1)) == []


def test_bad_entries_are_skipped_not_guessed(monkeypatch, tmp_path):
    out = _members(monkeypatch, tmp_path, """members:
  "[[P_KID1]]": { role: chlid, send: true }
  "[[P_NOBODY]]": { role: adult, send: true }
  "[[P_KID2]]": child
  "[[P_KID3]]": { role: child, later: [{ from: soon, role: adult }] }
  "[[P_MOM]]": { role: adult, notify_service: phone, send: "yes" }
""")
    assert [(m.token, m.send) for m in out] == [(MOM, False)]       # only a real `true` sends


@pytest.mark.parametrize("today, role", [(date(2030, 4, 30), "child"), (date(2030, 5, 1), "teen")])
def test_a_role_changes_on_its_date(monkeypatch, tmp_path, today, role):
    out = _members(monkeypatch, tmp_path, """members:
  "[[P_KID1]]": { role: child, later: [{ from: 2030-05-01, role: teen }] }""", today)
    assert out[0].role == role


# ---- delivery --------------------------------------------------------------

@pytest.fixture()
def house(monkeypatch, tmp_path):
    sent, events = {}, []
    monkeypatch.setattr(config, "MEMBERS_PATH", ROOT / "fixtures" / "members.fixture.yaml")
    monkeypatch.setattr(config, "PREVIEW_DIR", tmp_path / "previews")
    monkeypatch.setattr(b.ha, "call_service", lambda d, s, data: sent.setdefault(s, []).append(data["message"]))
    monkeypatch.setattr(b.events, "emit", lambda *a, **k: events.append((a, k)))
    monkeypatch.setattr("app.policy.Policy.in_quiet_hours", lambda self, now: False)
    return SimpleNamespace(sent=sent, events=events, previews=tmp_path / "previews")


ACTION = {"action_type": "send_briefing", "entity": DAD, "why": "w",
          "message": f"{JORDAN} sees the dentist and the mortgage is due."}
PLAN = json.loads(json.loads((ROOT / "fixtures/llm/reviser/001.json").read_text())["content"]["parts"][0]["text"])
DOC = {"action": ACTION, "items": PLAN["items"], "run_id": "smoke"}


def test_the_whole_family_on_the_fixture_day(house, capsys):
    b.deliver(DOC, POLICY, TMAP)
    assert house.sent["hearth_test_mom"] == [
        "Good morning Casey! Today's briefing for Alex:\nJordan sees the dentist and the mortgage is due."]
    [riley], [jordan] = house.sent["hearth_test_kid1"], house.sent["hearth_test_kid2"]
    assert riley.startswith("Good morning Riley!\n• Soccer") and riley.count("•") == 4 and "Dentist" not in riley
    assert "Dentist" in jordan and "Soccer" not in jordan and "slip" not in jordan
    assert set(house.sent) == {"hearth_test_mom", "hearth_test_kid1", "hearth_test_kid2"}   # the lead has it already
    assert len(list(house.previews.iterdir())) == 2                      # send is not true: preview only
    # Events can leave the house: totals, and nothing about any one person.
    assert house.events == [(("family_briefed",), {"sent": 3, "preview": 2})]
    log = capsys.readouterr().out.lower()
    assert "[[p_kid1]]: sent" in log
    assert not any(w in log for w in ("soccer", "dentist", "mortgage", "riley", "dinner", "child"))


def test_nothing_to_say_sends_nothing(house):
    b.deliver({**DOC, "items": None}, POLICY, TMAP)
    assert set(house.sent) == {"hearth_test_mom"} and not house.previews.exists()


def test_nobody_is_woken_in_quiet_hours(house, monkeypatch):
    monkeypatch.setattr("app.policy.Policy.in_quiet_hours", lambda self, now: True)
    b.deliver(DOC, POLICY, TMAP)
    assert house.sent == {} and house.events[0][1]["quiet_hours"] == 3


def test_a_briefing_from_an_older_day_goes_no_further_than_the_lead(house):
    today = datetime.now(POLICY.tz).date()
    b.deliver({**DOC, "run_id": f"{today - timedelta(days=1)}"}, POLICY, TMAP)
    assert house.sent == {}
    b.deliver({**DOC, "run_id": f"{today}-rerun"}, POLICY, TMAP)
    assert "hearth_test_kid1" in house.sent


def test_one_unreachable_phone_does_not_cost_the_others(house, monkeypatch):
    def call(domain, service, data):
        if service == "hearth_test_mom":
            raise ConnectionError("off")
        house.sent.setdefault(service, []).append(data["message"])

    monkeypatch.setattr(b.ha, "call_service", call)
    b.deliver(DOC, POLICY, TMAP)
    assert "hearth_test_kid1" in house.sent and "hearth_test_kid2" in house.sent
    assert house.events[0][1]["failed"] == 1


@pytest.mark.parametrize("content", [
    b"members: [unclosed", b"members: [a, b]", b"[1, 2]", b"just words", "members: {}".encode("utf-16"), b""])
def test_a_broken_members_file_briefs_nobody_and_never_raises(house, monkeypatch, tmp_path, content):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(content)
    monkeypatch.setattr(config, "MEMBERS_PATH", bad)
    b.deliver(DOC, POLICY, TMAP)
    assert house.sent == {}


def test_the_poller_briefs_the_family_after_the_lead(house, monkeypatch):
    from house import action_poller as poller

    order, doc = [], MagicMock()
    doc.collection().document().update.side_effect = lambda x: order.append(x["status"])
    monkeypatch.setattr(poller, "db", lambda: doc)
    monkeypatch.setattr(poller.mail_guard, "held_notice", lambda: ("", []))
    monkeypatch.setattr(poller.ha, "call_service", lambda d, s, data: order.append(s))
    poller._execute("x", {**DOC, "created_at": datetime.now().astimezone()}, TMAP)
    assert order[0] == config.NOTIFY_SERVICE and "hearth_test_kid1" in order and order[-1] == "done"


# ---- from the plan to the house --------------------------------------------

def _dispatch(monkeypatch, actions, **state):
    from app import dispatcher

    docs = MagicMock()
    monkeypatch.setattr(dispatcher, "db", lambda: docs)
    monkeypatch.setattr("app.runcontrol.record_plan", lambda *a: None)
    state = {"run_id": "r", "day_plan": {
        "summary": "s", "briefing_md": "b", "actions": actions, "items": PLAN["items"]}, **state}

    async def run():
        async for _ in dispatcher.Dispatcher(name="d")._run_async_impl(
                SimpleNamespace(session=SimpleNamespace(state=state))):
            pass

    loop = asyncio.new_event_loop()     # leaves the shared loop alone for other tests
    loop.run_until_complete(run())
    loop.close()
    return ["items" in c.args[0] for c in docs.collection().document().create.call_args_list]


PAUSE = {"action_type": "media_pause", "entity": "media_player.family_tv", "why": "w"}


def test_the_facts_travel_once_with_the_lead_briefing(monkeypatch):
    actions = [PAUSE, ACTION, {**ACTION, "message": "Again."}]
    assert _dispatch(monkeypatch, actions, policy_approved=True) == [False, True, False]


@pytest.mark.parametrize("state", [{}, {"policy_approved": False}, {"policy_approved": "yes"}])
def test_facts_the_critic_did_not_pass_never_leave(monkeypatch, state):
    assert _dispatch(monkeypatch, [ACTION], **state) == [False]          # the lead's briefing still goes


@pytest.mark.parametrize("bad", [
    None, "text", {"a": 1}, [None], [_item(topic="reminder")], [{**_item(), "about": RILEY}], [{"text": "x"}]])
def test_a_badly_written_fact_does_not_cost_the_plan(bad):
    good = [_item()] if isinstance(bad, list) else []
    items = bad + good if isinstance(bad, list) else bad
    plan = DayPlan.model_validate({"summary": "s", "briefing_md": "b", "items": items})
    assert [i.model_dump(exclude_defaults=True) for i in plan.items] == good


@pytest.mark.parametrize("change, kept", [
    ({}, True), ({"plan_hash": "other"}, False), ({"policy_findings": [{"rule": "x"}]}, False),
    ({"critique": {"grade": "fail", "plan_hash": "h"}}, False), ({"critique": None}, False)])
def test_a_plan_the_critic_passed_is_not_rewritten(change, kept):
    from app.agent import keeps_a_passed_plan

    state = {"day_plan": PLAN, "plan_hash": "h", "critique": {"grade": "pass", "plan_hash": "h"}, **change}
    answer = keeps_a_passed_plan(SimpleNamespace(state=state))
    assert (json.loads(answer.parts[0].text) == PLAN) if kept else answer is None


def test_real_family_roles_are_never_committed():
    private = {line for line in (ROOT / ".gitignore").read_text().splitlines() if line.startswith("config/")}
    assert private == {f"config/{name}" for name in ("token_map.local.json", "members.local.yaml", "ahead.local.yaml", "sources.local.yaml",
                                                         "wall_calendar.local.yaml")}
    for name in (".dockerignore", ".gcloudignore"):     # nor built into an image
        rules = (ROOT / name).read_text().splitlines()
        assert all(any(fnmatch(path, rule) for rule in rules) for path in private), name
