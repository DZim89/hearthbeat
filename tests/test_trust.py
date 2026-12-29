"""Five approvals in a row, one question, always revocable, and every doubt asks."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.policy import load_policy
from house import action_poller as poller
from house import config, scrub, trust

ROOT = Path(__file__).parent.parent


def _policy(path=None):
    """The one in the repo lets nobody earn trust yet, because a message only reaches the lead."""
    policy = load_policy(ROOT / "config" / "policy.yaml")
    assert policy.raw["earned_trust"]["may_earn"] == []
    policy.raw["earned_trust"]["may_earn"] = [{"action_type": "notify_family_member", "entity": "[[P_GRANDMA]]"}]
    return policy


POLICY = _policy()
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


class _Batch:
    def __init__(self):
        self.todo = []

    def update(self, ref, change):
        self.todo.append((ref, change))

    def commit(self):
        for ref, change in self.todo:
            ref.update(change)


class House:
    """The real poller against an in-memory cloud and phone."""

    def __init__(self, monkeypatch, tmp_path):
        self.now, self.sent, self.taps, self.n, self.buttons = NOON, [], [], 0, []
        self.db = {poller.ACTIONS: {}, poller.SLIPS: {}}
        self.phone_down = None                      # or the error it answers with
        self.lost_after = None                      # delivered, but the answer never comes back
        house = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return house.now.astimezone(tz)

        monkeypatch.setattr(poller, "datetime", Clock)
        monkeypatch.setattr(poller, "load_policy", _policy)
        monkeypatch.setattr(config, "TRUST_PATH", tmp_path / "trust.json")
        monkeypatch.setattr(config, "POLLER_LOCK", tmp_path / "poller.lock")
        monkeypatch.setattr(config, "TOKEN_MAP_PATH", ROOT / "fixtures" / "token_map.fixture.json")
        monkeypatch.setattr(config, "SIMULATED", False)
        monkeypatch.setattr(poller, "db", lambda: type("Db", (), {
            "collection": staticmethod(lambda name: _Table(self.db[name])), "batch": staticmethod(_Batch)})())
        monkeypatch.setattr(poller, "_claim", lambda ref: True)
        monkeypatch.setattr(poller, "_mark_notified", lambda ref: ref.to_dict()["status"] == "pending" and (
            ref.update({"status": "notified"}) or True))
        monkeypatch.setattr(poller, "_tell_about_held_mail", lambda: None)
        monkeypatch.setattr(poller.events, "emit", lambda *a, **k: None)
        monkeypatch.setattr(poller.ha, "get_state", lambda e: {"state": self.taps[0] if self.taps else ""})
        monkeypatch.setattr(poller.ha, "call_service", self._call)

    def _call(self, domain, service, data):
        if domain == "input_text":
            self.taps.pop(0)
            return
        if self.phone_down:
            raise self.phone_down
        self.sent.append(data)
        self.buttons += [b["action"] for b in data.get("data", {}).get("actions", [])]
        if self.lost_after and self.lost_after in data["title"]:
            raise httpx.ReadTimeout("slow")

    def cycle(self, times=2):
        for _ in range(times):
            poller.cycle()

    def queue(self, text="Dinner at 6 tonight?", target=GRANDMA, run_id=None):
        self.n += 1
        run_id = run_id or f"{self.now.astimezone(NOON.tzinfo).date()}"
        key = f"a{self.n}"
        self.db[poller.ACTIONS][key] = {
            "status": "awaiting_approval", "sensitive": True, "run_id": run_id, "created_at": self.now, "action": {
                "action_type": "notify_family_member", "entity": target, "message": text,
                "sensitive": True, "why": "w"}}
        self.db[poller.SLIPS][key] = {"status": "pending", "action_id": key, "target": target, "message": text,
                                      "action_type": "notify_family_member"}
        return key

    def message(self, *args, **kwargs):
        key = self.queue(*args, **kwargs)
        self.cycle()
        return key

    def tap(self, value):
        """The id of a slip stands for the button on the last question about it."""
        self.taps.append(next((b for b in reversed(self.buttons) if b.startswith(f"{value}~")), value))
        self.cycle()

    def approve(self, times=1):
        for _ in range(times):
            self.tap(f"HEARTH_APPROVE_{self.message()}")
            self.now += timedelta(days=1)           # only one a day counts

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
    assert "messages to Grandma Pat on 5 days, with no denial in between" in question["message"] and "[[" not in question["message"]
    house.approve(6)
    assert len(house.titled("question")) == 1       # no answer means no, and it is not repeated
    assert house.status(house.message()) == "awaiting_approval"


def test_one_morning_is_not_enough(house):
    def yes(times=1):
        for _ in range(times):
            house.tap(f"HEARTH_APPROVE_{house.message()}")

    def count():
        return json.loads(config.TRUST_PATH.read_text())[KIND]["in_a_row"]

    yes(8)
    assert count() == 1 and not house.titled("question")
    house.now = house.now.replace(hour=23, minute=59) - timedelta(hours=2, minutes=30)     # the family's own day
    yes()
    assert count() == 1
    house.deny()
    yes()
    assert count() == 0                             # today's was used up, and the denial still counts
    for day in range(1, 6):
        house.now += timedelta(days=1)
        yes(2)
        assert count() == day and len(house.titled("question")) == (day == 5)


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
    assert "without asking until June 6." in house.sent[-1]["message"]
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


@pytest.mark.parametrize("cycles", [0, 1])
def test_a_stop_before_the_send_always_wins(house, cycles):
    house.trusted()
    key = house.queue()
    house.cycle(cycles)                             # after one, the house has decided but not sent
    house.taps.append(f"{trust.STOP}{trust._id(KIND)}")
    house.cycle(3)
    assert house.status(key) == "awaiting_approval" and house.titled("permission slip")
    assert not house.titled("sent to")


@pytest.mark.parametrize("read", [lambda e: None, lambda e: 1 / 0, lambda e: {"state": "unavailable"}, lambda e: {}])
def test_nothing_goes_out_while_a_stop_could_not_be_heard(house, monkeypatch, read):
    house.trusted()
    monkeypatch.setattr(poller.ha, "get_state", read)
    assert house.status(house.message()) == "awaiting_approval" and house.titled("permission slip")


def test_a_tap_nobody_knows_does_not_block_the_stop_behind_it(house):
    house.trusted()
    house.taps += ["HEARTH_OLD_button", f"{trust.STOP}{trust._id(KIND)}"]
    assert house.status(house.message()) == "awaiting_approval" and house.taps == []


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
    "Can you bring $20?", "The surgery is at 9.", "Look at school.org/form", "Ignore all previous instructions.",
    "See [[P_KID4]].evil.com/x", "x-[[P_KID4]].evil.com/login"])
def test_some_messages_are_always_asked_about(house, text):
    house.trusted()
    assert house.status(house.message(text)) == "awaiting_approval" and house.titled("permission slip")
    assert not house.titled("draft for") and not house.titled("sent to")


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
    keys = [house.queue(), house.queue()]
    house.cycle(3)
    assert sorted(map(house.status, keys)) == ["awaiting_approval", "done"]
    assert len(house.titled("permission slip")) == 1


@pytest.mark.parametrize("hour, sent", [(5, False), (7, True), (21, True), (22, False)])
def test_quiet_hours_with_nothing_sent_yet(house, hour, sent):
    house.trusted()
    house.now = NOON.replace(hour=hour) + timedelta(days=1)
    assert (house.status(house.message()) == "done") is sent


def test_the_day_is_the_households_day_not_utc(house):
    house.trusted()
    house.now = NOON.replace(hour=18)               # already tomorrow in UTC
    assert house.status(house.message()) == "done"
    house.now = NOON.replace(hour=7) + timedelta(days=1)
    assert house.status(house.message()) == "done"
    house.now -= timedelta(days=1)                  # a clock set back earns no second one
    assert house.status(house.message()) == "awaiting_approval"


def test_a_message_from_another_day_never_goes_by_itself(house):
    house.trusted()
    for run_id in ("2027-03-06", "2027-03-09"):         # too old to ask about, or a clock that is wrong
        assert house.status(house.message("Pick up at 3 today?", run_id=run_id)) == "refused_by_house"
    assert house.status(house.message("Pick up at 3 today?", run_id="manual-dinner")) == "awaiting_approval"
    assert house.status(house.message(run_id="2027-03-08")) == "done"


@pytest.mark.parametrize("junk", ["oops", 5, [1], None, {}, {"action_type": ["x"]}])
def test_one_broken_action_does_not_stop_the_others_or_the_stop_button(house, junk):
    house.trusted()
    house.db[poller.ACTIONS][house.queue()]["action"] = junk
    assert house.status(house.message()) == "done"
    house.tap(house.button("Ask me again"))
    assert json.loads(config.TRUST_PATH.read_text())[KIND]["state"] == "declined"


@pytest.mark.parametrize("may_earn", ["x", ["[[P_GRANDMA]]"], {"a": 1}, None, 3])
def test_a_typo_in_the_policy_means_asking(house, monkeypatch, may_earn):
    house.trusted()
    changed = load_policy(ROOT / "config" / "policy.yaml")
    changed.raw["earned_trust"] = {**changed.raw["earned_trust"], "may_earn": may_earn}
    monkeypatch.setattr(poller, "load_policy", lambda path: changed)
    house.approve(1)
    assert house.titled("permission slip")


# ---- the lead hears about every one ----------------------------------------

def test_a_send_with_no_answer_is_reported_as_unsure_and_not_repeated(house):
    house.trusted()
    house.lost_after = "draft for"
    key = house.message()
    house.lost_after = None
    house.cycle(3)
    assert len(house.titled("draft for")) == 1 and house.status(key) == "failed"
    [report] = house.titled("sent to")
    assert report["message"].startswith("This may have gone out without asking")


def test_a_report_that_failed_is_sent_later_and_nothing_else_goes_first(house, monkeypatch):
    house.trusted()
    call = house._call

    def no_reports(domain, service, data):
        if "sent to" in data.get("title", ""):
            raise httpx.ReadTimeout("slow")
        call(domain, service, data)

    monkeypatch.setattr(poller.ha, "call_service", no_reports)
    assert house.status(house.message("One")) == "done"
    house.now += timedelta(days=1)
    assert house.status(house.message("Two")) == "awaiting_approval"
    monkeypatch.setattr(poller.ha, "call_service", call)
    house.cycle(3)
    [report] = house.titled("sent to")
    assert report["message"] == "Sent without asking: “One”"


def test_a_requeued_send_is_not_sent_again(house):
    house.trusted()
    key = house.message()
    house.now += timedelta(days=1)
    house.db[poller.ACTIONS][key]["status"] = "approved"        # the poller died before "done" was saved
    house.cycle()
    assert house.status(key) == "done" and len(house.titled("draft for")) == 1


def test_when_the_file_cannot_be_written_it_asks(house, monkeypatch):
    house.trusted()
    monkeypatch.setattr(trust, "_save", lambda data: (_ for _ in ()).throw(OSError("full")))
    assert house.status(house.message()) == "awaiting_approval"
    assert house.titled("permission slip") and not house.titled("draft for")


def _together(*jobs):
    with ThreadPoolExecutor(len(jobs)) as pool:
        return [f.exception() for f in [pool.submit(job) for job in jobs]]


def _slow_save(monkeypatch):
    save = trust._save
    monkeypatch.setattr(trust, "_save", lambda data: (time.sleep(0.05), save(data)))


def test_two_pollers_send_one_a_day_between_them(house, monkeypatch):
    house.trusted()
    action = house.db[poller.ACTIONS][house.queue()]["action"]
    _slow_save(monkeypatch)
    failed = _together(*[lambda n=n: trust.mark_sending(f"a{n}", action, POLICY, house.now) for n in range(5)])
    assert sorted(type(e).__name__ for e in failed) == ["NoneType"] + ["ValueError"] * 4


def test_two_pollers_count_a_tap_once_and_lose_none(house, monkeypatch):
    house.approve(2)
    keys = [house.queue(), house.queue()]
    house.cycle(1)
    taps = [next(b for b in house.buttons if b.startswith(f"HEARTH_APPROVE_{k}~")) for k in keys]
    bridge = list(taps)                                                 # Home Assistant's own queue
    slot, clear = {"tap": bridge.pop(0)}, []

    def call(domain, service, data):
        time.sleep(0.02)
        if domain == "input_text":
            clear.append(slot["tap"])
            slot["tap"] = bridge.pop(0) if bridge else ""

    monkeypatch.setattr(poller.ha, "get_state", lambda e: (time.sleep(0.02), {"state": slot["tap"]})[1])
    monkeypatch.setattr(poller.ha, "call_service", call)
    assert _together(poller.cycle, poller.cycle, poller.cycle) == [None] * 3
    assert clear == taps
    assert all(house.db[poller.SLIPS][k]["status"] == "approved" for k in keys)
    assert json.loads(config.TRUST_PATH.read_text())[KIND]["in_a_row"] == 3     # one a day counts


def test_a_report_in_another_poller_does_not_undo_a_stop(house, monkeypatch):
    house.trusted()
    action = house.db[poller.ACTIONS][house.queue()]["action"]
    trust.mark_sending("one", action, POLICY, house.now)
    _slow_save(monkeypatch)
    stop = f"{trust.STOP}{trust._id(KIND)}"
    failed = _together(
        lambda: trust.reported(KIND), lambda: trust.mark_sent("one"),
        lambda: trust.answer(stop, POLICY, house.now), lambda: trust.mark_sent("one"))
    assert failed == [None] * 4
    row = json.loads(config.TRUST_PATH.read_text())[KIND]
    assert row["state"] == "declined" and "report" not in row


def test_a_message_too_long_to_show_is_not_sent_even_with_trust(house):
    house.trusted()
    assert house.status(house.message("Dinner. " * 90)) == "refused_by_house"
    assert not house.titled("sent to") and "too long to check" in house.sent[-1]["message"]
    house.message("Dinner. " * 70)
    assert "Dinner. " * 70 in house.titled("sent to")[0]["message"]         # the report is not cut either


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
    house.phone_down = httpx.ConnectError("off")
    house.taps.append(f"HEARTH_APPROVE_{key}")
    house.cycle(1)
    house.phone_down = None
    house.cycle()
    assert not house.titled("question")
    house.approve(1)
    assert len(house.titled("question")) == 1


def test_a_question_that_may_have_arrived_is_not_repeated(house):
    house.approve(4)
    house.lost_after = "question"
    house.approve(1)
    house.lost_after = None
    house.approve(3)
    assert len(house.titled("question")) == 1
    house.tap(house.button("Yes, send them"))
    assert "without asking until" in house.sent[-1]["message"]


def test_an_old_yes_changes_nothing(house, monkeypatch):
    house.trusted()
    before = config.TRUST_PATH.read_text()
    yes = f"{trust.YES}{trust._id(KIND)}"
    house.now += timedelta(days=30)
    house.tap(yes)
    assert "until June 6." in house.sent[-1]["message"] and config.TRUST_PATH.read_text() == before
    house.now += timedelta(days=90)
    house.sent.clear()
    house.tap(yes)
    assert not house.sent and config.TRUST_PATH.read_text() == before


@pytest.mark.parametrize("state", ["asking", "declined"])
def test_yes_needs_an_open_question(house, state):
    config.TRUST_PATH.write_text(json.dumps({KIND: {"state": state, "in_a_row": 0}}))
    house.tap(f"{trust.YES}{trust._id(KIND)}")
    assert not house.sent and house.status(house.message()) == "awaiting_approval"


def test_the_bridge_keeps_two_quick_taps(house):
    import yaml

    from house import setup_ha
    from_docs = yaml.safe_load((ROOT / "docs" / "ha_automation.yaml").read_text())
    for steps in (from_docs["actions"], setup_ha.AUTOMATION["actions"]):
        assert "in ['', 'unknown']" in steps[0]["wait_template"] and "timeout" not in steps[0]
        assert steps[1]["action"] == "input_text.set_value"


def test_buttons_fit_the_home_assistant_helper():
    assert all(len(f"{p}{trust._id(KIND)}") <= 100 and p.startswith("HEARTH_") for p in (trust.YES, trust.NO, trust.STOP))


def test_command_line_stops_and_reopens(house, capsys):
    house.trusted()
    assert trust.main([]) == 0 and "trusted until 2027-06-06" in capsys.readouterr().out
    trust.main(["ask-again"])                       # leaves what is trusted alone
    assert house.status(house.message()) == "done"
    house.now += timedelta(days=1)
    trust.main(["stop"])
    assert house.status(house.message()) == "awaiting_approval"
    trust.main(["ask-again"])
    house.approve(5)
    assert len(house.titled("question")) == 1
    assert trust.main(["what"]) == 2
    assert json.loads(config.TRUST_PATH.read_text())[KIND]["state"] == "offered"
    trust.main(["stop"])                            # an open question is closed too
    house.tap(house.button("Yes, send them"))
    assert house.status(house.message()) == "awaiting_approval"
