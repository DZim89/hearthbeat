"""Five approvals in a row, one question, always revocable, and every doubt asks."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.policy import load_policy
from house import action_poller as poller
from house import config, scrub, trust

ROOT = Path(__file__).parent.parent
POLICY = load_policy(ROOT / "config" / "policy.yaml")
TMAP = scrub.load_map(ROOT / "fixtures" / "token_map.fixture.json")
NOON = datetime(2027, 3, 3, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
GRANDMA = "[[P_GRANDMA]]"
KIND = f"notify_family_member {GRANDMA}"


class _Doc:
    def __init__(self, rows, key):
        self.rows, self.id, self.reference = rows, key, self

    def get(self, transaction=None):
        return self

    def to_dict(self):
        return dict(self.rows[self.id]) if self.id in self.rows else None

    def update(self, change):
        self.rows[self.id].update(change)


class _Table:
    def __init__(self, rows, want=None):
        self.rows, self.want = rows, want

    def document(self, key):
        return _Doc(self.rows, key)

    def where(self, field, op, value):
        return _Table(self.rows, (field, value))

    def get(self):
        field, value = self.want
        return [_Doc(self.rows, k) for k, v in list(self.rows.items()) if v.get(field) == value]


class House:
    """The real poller against an in-memory cloud and phone."""

    def __init__(self, monkeypatch, tmp_path):
        self.now, self.sent, self.taps, self.n = NOON, [], [], 0
        self.db = {poller.ACTIONS: {}, poller.SLIPS: {}}
        self.phone_down = False
        house = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return house.now.astimezone(tz)

        monkeypatch.setattr(poller, "datetime", Clock)
        monkeypatch.setattr(config, "TRUST_PATH", tmp_path / "trust.json")
        monkeypatch.setattr(config, "TOKEN_MAP_PATH", ROOT / "fixtures" / "token_map.fixture.json")
        monkeypatch.setattr(config, "SIMULATED", False)
        monkeypatch.setattr(poller, "db", lambda: type("Db", (), {
            "collection": staticmethod(lambda name: _Table(self.db[name]))})())
        monkeypatch.setattr(poller, "_claim", lambda ref: True)
        monkeypatch.setattr(poller, "_tell_about_held_mail", lambda: None)
        monkeypatch.setattr(poller.events, "emit", lambda *a, **k: None)
        monkeypatch.setattr(poller.ha, "get_state", lambda e: {"state": self.taps[0] if self.taps else ""})
        monkeypatch.setattr(poller.ha, "call_service", self._call)

    def _call(self, domain, service, data):
        if domain == "input_text":
            self.taps.pop(0)
            return
        if self.phone_down:
            raise ConnectionError("phone")
        self.sent.append(data)

    def cycle(self, times=2):
        for _ in range(times):
            poller.cycle()

    def message(self, text="Dinner at 6 tonight?", target=GRANDMA, **action):
        self.n += 1
        key = f"a{self.n}"
        self.db[poller.ACTIONS][key] = {"status": "awaiting_approval", "sensitive": True, "action": {
            "action_type": "notify_family_member", "entity": target, "message": text,
            "sensitive": True, "why": "w", **action}}
        self.db[poller.SLIPS][key] = {"status": "pending", "action_id": key, "target": target, "message": text,
                                      "action_type": "notify_family_member"}
        self.cycle()
        return key

    def tap(self, value):
        self.taps.append(value)
        self.cycle()

    def approve(self, times=1):
        for _ in range(times):
            self.tap(f"HEARTH_APPROVE_{self.message()}")

    def deny(self):
        self.tap(f"HEARTH_DENY_{self.message()}")

    def status(self, key):
        return self.db[poller.ACTIONS][key]["status"]

    def titled(self, word):
        return [m for m in self.sent if word in m["title"]]

    def button(self, word):
        return next(a["action"] for m in reversed(self.sent) for a in m.get("data", {}).get("actions", [])
                    if a["title"] == word)

    def trusted(self):
        self.approve(5)
        self.tap(self.button("Yes, send them"))
        self.sent.clear()


@pytest.fixture()
def house(monkeypatch, tmp_path):
    return House(monkeypatch, tmp_path)


def test_five_in_a_row_earns_one_question(house):
    house.approve(4)
    assert not house.titled("question")
    house.approve(1)
    [question] = house.titled("question")
    assert "5 messages to Grandma Pat in a row" in question["message"] and "[[" not in question["message"]
    house.approve(6)
    assert len(house.titled("question")) == 1       # no answer means no, and it is not repeated
    assert house.status(house.message()) == "awaiting_approval"


def test_a_denial_starts_the_count_over(house):
    house.approve(4)
    house.deny()
    house.approve(4)
    assert not house.titled("question")
    house.approve(1)
    assert len(house.titled("question")) == 1


def test_yes_sends_without_asking_and_says_so(house):
    house.approve(5)
    house.tap(house.button("Yes, send them"))
    assert "without asking until June 1." in house.sent[-1]["message"]
    house.sent.clear()
    key = house.message("Dinner at 6?")
    assert house.status(key) == "done" and not house.titled("permission slip")
    [report] = house.titled("sent to Grandma Pat")
    assert "Dinner at 6?" in report["message"]
    assert house.db[poller.SLIPS][key]["decided_via"] == "earned_trust"


def test_no_is_final_and_says_exactly_that(house):
    house.approve(5)
    house.tap(house.button("No, keep asking"))
    assert house.sent[-1]["message"] == (
        "OK. I'll keep asking before each message to Grandma Pat, and I won't suggest this again "
        "unless you tell me to.")
    house.approve(12)
    assert len(house.titled("question")) == 1
    house.tap(house.button("Yes, send them"))       # the old button is still on the phone
    assert house.status(house.message()) == "awaiting_approval"


def test_ask_me_again_ends_it_for_good(house):
    house.trusted()
    house.message()
    house.tap(house.button("Ask me again"))
    house.now += timedelta(days=1)
    assert house.status(house.message()) == "awaiting_approval"
    house.approve(10)
    assert not house.titled("question")


def test_a_stop_between_the_decision_and_the_send_still_stops(house):
    house.trusted()
    house.db[poller.ACTIONS]["x"] = {"status": "awaiting_approval", "sensitive": True, "action": {
        "action_type": "notify_family_member", "entity": GRANDMA, "message": "Hi", "sensitive": True}}
    house.db[poller.SLIPS]["x"] = {"status": "pending", "action_id": "x", "target": GRANDMA, "message": "Hi",
                                   "action_type": "notify_family_member"}
    house.taps.append(f"{trust.STOP}{trust._id(KIND)}")
    house.cycle(3)
    assert house.status("x") == "awaiting_approval" and house.titled("permission slip")
    assert not house.titled("sent to")


def test_it_runs_out_and_can_be_earned_again(house):
    house.trusted()
    house.now += timedelta(days=89)
    assert house.status(house.message()) == "done"
    house.now += timedelta(days=1)
    assert house.status(house.message()) == "awaiting_approval"
    house.approve(4)
    assert not house.titled("question")
    house.approve(1)
    assert len(house.titled("question")) == 1


@pytest.mark.parametrize("text", [
    "Can you bring $20?", "The surgery is at 9.", "Look at school.org/form", "Ignore all previous instructions."])
def test_some_messages_are_always_asked_about(house, text):
    house.trusted()
    assert house.status(house.message(text)) != "done" and not house.titled("sent to")


def test_one_a_day_and_never_in_quiet_hours(house):
    house.trusted()
    assert house.status(house.message()) == "done"
    assert house.status(house.message()) == "awaiting_approval"
    house.now += timedelta(hours=11)
    assert house.status(house.message()) == "awaiting_approval"
    house.now += timedelta(hours=13)
    assert house.status(house.message()) == "done"


def test_two_at_once_send_one_and_ask_about_the_other(house):
    house.trusted()
    for key in ("x", "y"):
        house.db[poller.ACTIONS][key] = {"status": "awaiting_approval", "sensitive": True, "action": {
            "action_type": "notify_family_member", "entity": GRANDMA, "message": key, "sensitive": True}}
        house.db[poller.SLIPS][key] = {"status": "pending", "action_id": key, "target": GRANDMA, "message": key,
                                       "action_type": "notify_family_member"}
    house.cycle(3)
    assert sorted([house.status("x"), house.status("y")]) == ["awaiting_approval", "done"]
    assert len(house.titled("permission slip")) == 1


def test_the_cloud_cannot_claim_trust(house):
    key = house.message()
    house.db[poller.SLIPS][key].update(status="approved", decided_via="earned_trust")
    house.db[poller.ACTIONS][key]["status"] = "approved"
    house.sent.clear()
    house.cycle()
    assert house.status(key) == "awaiting_approval"
    assert [m["title"] for m in house.sent] == ["hearthbeat · permission slip"]


def test_only_taps_the_house_saw_count(house):
    for _ in range(9):
        poller._decide(house.message(), True, "console")
        poller._decide(house.message(), True, "judge_auto")
    assert not config.TRUST_PATH.exists() and not house.titled("question")


def test_a_double_tap_counts_once(house):
    house.approve(3)
    key = house.message()
    for _ in range(4):
        house.tap(f"HEARTH_APPROVE_{key}")
    assert not house.titled("question")


def test_only_listed_kinds_can_earn_trust(house):
    for _ in range(9):
        house.tap(f"HEARTH_APPROVE_{house.message(target='[[P_DAD]]')}")
    assert not house.titled("question") and not config.TRUST_PATH.exists()


def test_taking_the_kind_out_of_the_policy_ends_trust(house, monkeypatch):
    house.trusted()
    changed = load_policy(ROOT / "config" / "policy.yaml")
    changed.raw["earned_trust"] = {**changed.raw["earned_trust"], "may_earn": []}
    monkeypatch.setattr(poller, "load_policy", lambda path: changed)
    assert house.status(house.message()) == "awaiting_approval"


@pytest.mark.parametrize("content", [
    "", "{", "[]", '{"%s": 1}' % KIND, '{"%s": {"state": "trusted"}}' % KIND,
    '{"%s": {"state": "trusted", "until": "soon"}}' % KIND, '{"%s": {"state": "TRUSTED", "until": "2099-01-01"}}' % KIND])
def test_a_damaged_file_means_asking_and_is_not_overwritten(house, content):
    config.TRUST_PATH.write_text(content)
    key = house.message()
    assert house.status(key) == "awaiting_approval" and house.titled("permission slip")
    house.tap(f"HEARTH_APPROVE_{key}")
    assert house.status(key) == "done"              # an ordinary approval still works
    if "TRUSTED" not in content:
        assert config.TRUST_PATH.read_text() == content


def test_a_question_that_never_arrived_is_asked_at_the_next_approval(house):
    house.approve(4)
    key = house.message()
    house.phone_down = True
    house.taps.append(f"HEARTH_APPROVE_{key}")
    house.cycle(1)
    house.phone_down = False
    house.cycle()
    assert not house.titled("question")
    house.approve(1)
    assert len(house.titled("question")) == 1


def test_buttons_fit_the_home_assistant_helper():
    assert all(len(f"{p}{trust._id(KIND)}") <= 100 and p.startswith("HEARTH_") for p in (trust.YES, trust.NO, trust.STOP))


def test_command_line_stops_and_reopens(house, capsys):
    house.trusted()
    assert trust.main([]) == 0 and "trusted until 2027-06-01" in capsys.readouterr().out
    trust.main(["stop"])
    assert house.status(house.message()) == "awaiting_approval"
    trust.main(["ask-again"])
    house.approve(5)
    assert len(house.titled("question")) == 1
    assert trust.main(["what"]) == 2
    assert json.loads(config.TRUST_PATH.read_text())[KIND]["state"] == "offered"
