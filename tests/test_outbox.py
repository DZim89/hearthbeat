"""Nothing is lost without a word, nothing goes out twice, and a yes is for what was shown."""

import json
import sys
from datetime import timedelta

import httpx
import pytest
from test_trust import NOON, House

from app.policy import load_policy
from house import action_poller as poller
from house import config, outbox

REQUEST = httpx.Request("POST", "http://10.0.0.5:8123/api/services/notify/mobile_app_rileys_phone")


def _says(code):
    return httpx.HTTPStatusError(f"{code} for url {REQUEST.url}", request=REQUEST,
                                 response=httpx.Response(code, request=REQUEST))


@pytest.fixture()
def house(monkeypatch, tmp_path):
    house = House(monkeypatch, tmp_path)
    monkeypatch.setattr(poller, "load_policy", load_policy)     # as it is in the repo
    monkeypatch.setattr(poller.mail_guard, "held_notice", lambda **k: ("", []))
    house.family = []
    monkeypatch.setattr(poller.briefings, "deliver", lambda doc, *a: house.family.append(doc["run_id"]))
    return house


def _add(house, key="b", run_id=None, **action):
    house.db[poller.ACTIONS][key] = {"status": "approved", "run_id": run_id or f"{house.now.date()}", "action": {
        "action_type": "send_briefing", "entity": "[[P_DAD]]", "message": "[[P_KID1]] has a slip.", "why": "w", **action}}
    return key


DINNER = {"action_type": "calendar_create_event", "entity": "calendar.hearthbeat_family", "title": "Dinner"}


# ---- 3: honest about who gets it --------------------------------------------

def test_a_message_for_grandma_is_called_a_draft(house):
    house.tap(f"HEARTH_APPROVE_{house.message('Dinner at 7?')}")
    slip, draft = house.sent
    assert "Draft for Grandma" in slip["message"] and "I can't message Grandma" in slip["message"]
    assert draft["title"].startswith("hearthbeat · draft for Grandma")
    assert draft["message"].startswith("Dinner at 7?\n\n") and "was not sent to Grandma" in draft["message"]


def test_a_message_that_only_reaches_the_lead_earns_no_trust(house):
    for _ in range(7):
        house.tap(f"HEARTH_APPROVE_{house.message()}")
    assert not house.titled("a question") and not config.TRUST_PATH.exists()


# ---- 4: a yes is for what was shown -----------------------------------------

def test_the_whole_message_is_shown_and_sent(house):
    text = "Dinner tonight. " + "z" * 500 + " Bring the car keys."
    house.tap(f"HEARTH_APPROVE_{house.message(text)}")
    slip, draft = house.sent
    assert f"“{text}”" in slip["message"] and draft["message"].startswith(text + "\n\n")


def test_what_does_not_fit_is_not_offered(house):
    key = house.message("Dinner. " * 90)
    assert house.status(key) == "refused_by_house" and house.db[poller.SLIPS][key]["status"] == "expired"
    house.tap(f"HEARTH_APPROVE_{key}")
    [note] = house.sent
    assert "Grandma" in note["message"] and "too long to check" in note["message"] and "actions" not in note.get("data", {})


@pytest.mark.parametrize("change", [{"message": "Send money."}, {"entity": "[[P_DAD]]"}, {"title": "x"}])
def test_what_changed_after_the_yes_is_asked_about_again(house, change):
    key = house.message("Dinner at 7?")
    poller._decide(key, True, "ha_mobile")
    house.db[poller.ACTIONS][key]["action"].update(change)
    house.sent.clear()
    house.cycle(1)
    assert [m["title"] for m in house.sent] == ["hearthbeat · permission slip"]
    assert house.status(key) == "awaiting_approval"


def test_a_yes_to_something_that_was_never_shown_is_asked_about(house):
    key = house.queue()
    house.db[poller.SLIPS][key].update(status="approved", decided_via="ha_mobile")
    house.db[poller.ACTIONS][key]["status"] = "approved"
    house.cycle(1)
    assert [m["title"] for m in house.sent] == ["hearthbeat · permission slip"]


# ---- 5: a plan is for its own day -------------------------------------------

@pytest.mark.parametrize("days", [1, 9])
def test_an_old_yes_sends_nothing_and_says_so(house, days):
    key = house.message("Can we move dinner tonight to 7?")
    house.now += timedelta(days=days)
    house.sent.clear()
    house.tap(f"HEARTH_APPROVE_{key}")
    assert house.status(key) == "refused_by_house"
    [note] = house.sent
    assert "too old, so nothing was sent" in note["message"] and "Grandma" in note["message"]


def test_after_a_week_off_nothing_old_happens(house):
    keys = [_add(house, "b"), _add(house, "tv", action_type="media_pause", entity="media_player.family_tv"),
            _add(house, "past", **DINNER, start_iso="2027-03-04T17:00:00", end_iso="2027-03-04T18:00:00"), house.queue()]
    house.now += timedelta(days=7)
    house.cycle(3)
    assert house.sent == [] and house.family == [] and {house.status(k) for k in keys} == {"refused_by_house"}


def test_an_event_that_is_still_ahead_may_come_late(house, monkeypatch):
    calls = []
    monkeypatch.setattr(poller.ha, "call_service", lambda domain, *a: calls.append(domain))
    _add(house, **DINNER, start_iso="2027-03-10T17:00:00", end_iso="2027-03-10T18:00:00")
    house.now += timedelta(days=3)
    house.cycle(1)
    assert calls == ["calendar"] and house.status("b") == "done"


@pytest.mark.parametrize("made, status", [(NOON, "done"), (NOON - timedelta(days=1), "refused_by_house"),
                                          ("today", "refused_by_house"), (None, "refused_by_house")])
def test_a_run_named_by_hand_goes_by_when_it_was_made(house, made, status):
    _add(house, run_id="test-1")
    house.db[poller.ACTIONS]["b"]["created_at"] = made
    house.cycle(1)
    assert house.status("b") == status


def test_midnight_ends_the_tries_and_the_lead_hears(house):
    house.now = NOON.replace(hour=21)
    key = house.message()
    house.phone_down = None
    call, down = house._call, [True]

    def drafts_fail(domain, service, data):
        if "draft" in data.get("title", "") and down:
            raise _says(500)
        call(domain, service, data)

    poller.ha.call_service = drafts_fail        # undone with the rest of the stand-ins
    house.tap(f"HEARTH_APPROVE_{key}")
    house.now = NOON + timedelta(days=1)
    house.cycle(3)
    assert house.status(key) == "refused_by_house" and "from an earlier day" in house.sent[-1]["message"]


def test_a_question_about_an_event_says_when(house):
    key = _add(house, **DINNER, start_iso="2027-03-04T17:00:00", end_iso="2027-03-04T18:00:00", sensitive=True)
    house.db[poller.SLIPS][key] = {"status": "pending", "action_id": key}
    house.db[poller.ACTIONS][key]["status"] = "awaiting_approval"
    house.cycle(1)
    assert "“Dinner”\nFrom Thursday March 04 at 17:00\nTo Thursday March 04 at 18:00\nNote: “w”" in house.sent[0]["message"]


# ---- 7: not lost, and not twice ---------------------------------------------

@pytest.mark.parametrize("error", [_says(500), _says(503), _says(400), httpx.ConnectError("off")])
def test_a_restart_at_home_does_not_cost_the_briefing(house, error):
    _add(house)
    house.phone_down = error
    house.cycle(3)
    assert house.status("b") == "approved" and house.sent == [] and house.family == []
    assert "10.0.0.5" not in str(house.db) and "rileys_phone" not in str(house.db)      # what the cloud hears
    house.phone_down = None
    house.now += timedelta(minutes=2)
    house.cycle(3)
    assert [m["message"] for m in house.sent] == ["Riley has a slip."] and house.status("b") == "done"
    assert house.family == ["2027-03-03"]


def test_it_waits_between_tries_and_gives_up_out_loud(house, monkeypatch):
    tries, call = [], house._call

    def refuse_the_briefing(domain, service, data):
        if "briefing" in data.get("title", ""):
            tries.append(house.now)
            raise _says(500)
        call(domain, service, data)

    monkeypatch.setattr(poller.ha, "call_service", refuse_the_briefing)
    _add(house)
    for _ in range(300):
        house.cycle(1)
        house.now += timedelta(seconds=20)
    assert len(tries) == len(outbox.WAITS_S) + 1 and house.status("b") == "failed"
    assert timedelta(minutes=55) < tries[-1] - tries[0] < timedelta(minutes=75)
    [note] = house.sent
    assert "I gave up on the morning briefing" in note["message"] and "nothing went out" in note["message"]
    assert house.family == ["2027-03-03"]           # theirs may still work


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("cut"), _says(504)])
def test_when_it_is_not_sure_it_does_not_do_it_twice(house, monkeypatch, error):
    calls = []

    def call(domain, service, data):
        calls.append((domain, data))
        if domain == "calendar":
            raise error

    monkeypatch.setattr(poller.ha, "call_service", call)
    _add(house, **DINNER, start_iso="2027-03-04T17:00:00", end_iso="2027-03-04T18:00:00")
    house.cycle(3)
    house.db[poller.ACTIONS]["b"]["status"] = "approved"
    house.cycle(3)
    (first, _), (second, note) = calls
    assert (first, second) == ("calendar", "notify") and "not sure about adding “Dinner”" in note["message"]


def test_a_briefing_that_may_be_lost_comes_again_marked_as_a_repeat(house):
    _add(house)
    house.lost_after = "briefing"
    house.cycle(3)
    assert [m["title"] for m in house.sent] == ["hearthbeat · morning briefing", "hearthbeat"]
    assert "here it is again.\n\nRiley has a slip." in house.sent[1]["message"] and house.family == ["2027-03-03"]


def test_the_cloud_can_forget_that_it_went_out(house, monkeypatch):
    """The connection drops right after the send, so the cloud still says "to do"."""
    _add(house)
    done = poller._done
    monkeypatch.setattr(poller, "_done", lambda key: (_ for _ in ()).throw(ConnectionError("cloud")))
    house.cycle(1)
    assert house.status("b") == "approved" and len(house.sent) == 1         # _claim is a stand-in here
    monkeypatch.setattr(poller, "_done", done)
    house.cycle(3)
    assert len(house.sent) == 1 and house.family == ["2027-03-03"] and house.status("b") == "done"


def test_a_machine_that_stopped_halfway(house):
    _add(house, **DINNER, start_iso="2027-03-04T17:00:00", end_iso="2027-03-04T18:00:00")
    outbox.starting("b", house.now)
    house.cycle(3)
    assert house.status("b") == "unsure" and ["not sure" in m["message"] for m in house.sent] == [True]


def test_a_cloud_that_drops_is_not_a_broken_record(house, monkeypatch):
    monkeypatch.setattr(poller, "_said_broken", False)
    _add(house)
    monkeypatch.setattr(poller, "_claim", lambda ref: (_ for _ in ()).throw(ConnectionError("cloud")))
    with pytest.raises(ConnectionError):
        house.cycle(1)
    assert house.sent == []


def test_a_cloud_that_cannot_be_read_for_a_moment_costs_nothing(house, monkeypatch):
    _add(house)
    real, broken = poller._execute, [ConnectionError("cloud")]
    monkeypatch.setattr(poller, "_execute", lambda *a: (_ for _ in ()).throw(broken.pop()) if broken else real(*a))
    house.cycle(1)
    house.now += timedelta(minutes=1)
    house.cycle(1)
    assert len(house.sent) == 1 and house.status("b") == "done"


def test_a_note_is_told_once_and_not_at_night(house):
    outbox.add_note("Something about [[P_KID1]].")
    outbox.add_note("Something about [[P_KID1]].")
    house.now = NOON.replace(hour=22)
    house.cycle()
    assert house.sent == []
    house.now = NOON + timedelta(days=1)
    house.phone_down = httpx.ConnectError("off")
    house.cycle()
    house.phone_down = None
    house.lost_after = "hearthbeat"                 # no answer, so it may have arrived: again, but not every cycle
    house.cycle(9)
    assert [m["message"] for m in house.sent] == ["Something about Riley."]
    for _ in range(200):
        house.now += timedelta(minutes=1)
        house.cycle(1)
    assert 2 <= len(house.sent) <= 4 and outbox.notes() == []


@pytest.mark.parametrize("content", ["{", "[]", '{"actions": []}'])
def test_without_its_record_nothing_goes_out(house, monkeypatch, content):
    monkeypatch.setattr(poller, "_said_broken", False)
    _add(house)
    config.OUTBOX_PATH.write_text(content)
    house.cycle(3)
    [note] = house.sent
    assert "I've stopped sending" in note["message"] and house.status("b") == "approved"
    config.OUTBOX_PATH.unlink()
    house.cycle(1)
    assert house.status("b") == "done"


def test_a_full_disk_sends_nothing_rather_than_twice(house, monkeypatch):
    monkeypatch.setattr(poller, "_said_broken", False)
    _add(house)
    house.queue()
    monkeypatch.setattr(outbox.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    house.cycle(4)
    [note] = house.sent                             # not the briefing, and no question every 20 seconds
    assert "I've stopped sending" in note["message"]


def test_the_record_is_private_and_stays_small(house):
    outbox.sent("old", NOON - timedelta(days=30))
    outbox.sent("new", NOON)
    assert set(json.loads(config.OUTBOX_PATH.read_text())["actions"]) == {"new"}
    assert config.OUTBOX_PATH.stat().st_mode & 0o077 == 0 or sys.platform == "win32"


def test_the_family_never_gets_a_second_one(house):
    _add(house)
    house.cycle(1)
    house.db[poller.ACTIONS]["b"]["status"] = "approved"
    house.cycle(3)
    assert house.family == ["2027-03-03"] and len(house.sent) == 1


# ---- the rare cases ---------------------------------------------------------

def _stop_at(monkeypatch, module, name, times=1):
    """The machine stops there: SystemExit goes through every except."""
    real, left = getattr(module, name), [times]

    def call(*a, **k):
        if left[0]:
            left[0] -= 1
            raise SystemExit
        return real(*a, **k)

    monkeypatch.setattr(module, name, call)


def test_a_stop_before_the_family_was_told_does_not_cost_them_theirs(house, monkeypatch):
    _add(house)
    _stop_at(monkeypatch, outbox, "family_next")
    with pytest.raises(SystemExit):
        house.cycle(1)
    assert house.family == []
    house.cycle(3)
    assert house.family == ["2027-03-03"] and len(house.sent) == 1


def test_a_stop_while_expiring_does_not_swallow_the_answer(house, monkeypatch):
    key = house.message()
    house.now += timedelta(days=1)
    house.sent.clear()
    _stop_at(monkeypatch, poller, "_expire")
    with pytest.raises(SystemExit):
        house.tap(f"HEARTH_APPROVE_{key}")
    house.cycle(3)
    assert ["too old" in m["message"] for m in house.sent] == [True]


def test_what_was_given_up_stays_given_up(house, monkeypatch):
    _add(house)
    outbox.gave_up("b", house.now, "I gave up.")
    house.cycle(3)
    assert [m["message"] for m in house.sent] == ["I gave up."] and house.status("b") == "failed"


def test_an_old_briefing_does_not_come_back_as_todays(house):
    _add(house)
    outbox.starting("b", house.now)
    house.now += timedelta(days=7)
    house.cycle(3)
    [note] = house.sent
    assert "not sure about the morning briefing" in note["message"] and "slip" not in note["message"]


def test_home_assistant_hanging_for_a_minute_does_not_cost_the_briefing(house):
    _add(house)
    house.phone_down = httpx.ReadTimeout("slow")
    for _ in range(3):
        house.cycle(1)
        house.now += timedelta(seconds=20)
    house.phone_down = None
    house.now += timedelta(minutes=11)
    house.cycle(3)
    [note] = house.sent
    assert "here it is again.\n\nRiley has a slip." in note["message"]


def test_quiet_hours_end_the_tries_and_the_lead_hears(house, monkeypatch):
    house.now = NOON.replace(hour=21, minute=20)
    _add(house, action_type="notify_family_member", message="Milk is low.")
    house.phone_down = _says(500)
    house.cycle(1)
    house.phone_down = None
    house.now = NOON.replace(hour=21, minute=35)
    house.cycle(3)
    assert house.sent == [] and house.status("b") == "refused_by_house"
    house.now = NOON + timedelta(days=1)
    house.cycle(3)
    [note] = house.sent
    assert "Milk is low." in note["message"] and "quiet hours have started" in note["message"]


def test_a_yes_that_was_not_acted_on_before_midnight_is_told(house):
    key = house.message()
    poller._decide(key, True, "ha_mobile")
    house.now += timedelta(days=1)
    house.sent.clear()
    house.cycle(3)
    [note] = house.sent
    assert "Grandma" in note["message"] and "earlier day" in note["message"]


def test_a_question_that_may_have_arrived_is_not_repeated_every_cycle(house):
    house.queue()
    house.lost_after = "permission slip"
    house.cycle(9)
    assert len(house.sent) == 1
    for _ in range(100):
        house.now += timedelta(minutes=1)
        house.cycle(1)
    assert len(house.sent) == outbox.NO_ANSWER_TRIES


def test_a_question_the_cloud_did_not_hear_about_is_not_repeated(house, monkeypatch):
    house.queue()
    emit, broken = poller.events.emit, [1, 1, 1]
    monkeypatch.setattr(poller.events, "emit", lambda *a, **k: broken.pop() and 1 / 0 if broken else emit(*a, **k))
    house.db[poller.SLIPS]["a1"]["status"] = "pending"
    for _ in range(3):
        house.cycle(1)
        house.db[poller.SLIPS]["a1"]["status"] = "pending"
    assert len(house.sent) == 1


def test_a_button_on_an_older_question_does_nothing(house):
    key = house.message("Dinner at 7?")
    old = house.buttons[0]
    house.db[poller.ACTIONS][key]["action"]["message"] = "Send money."
    house.db[poller.SLIPS][key]["status"] = "pending"
    house.cycle(1)
    house.sent.clear()
    house.tap(old)
    [note] = house.sent
    assert "older question" in note["message"] and house.status(key) == "awaiting_approval"
    house.tap(house.buttons[-2])                    # the newest one still works
    assert house.status(key) == "done"


def test_a_yes_after_the_record_was_lost_is_asked_again(house):
    key = house.message()
    config.OUTBOX_PATH.unlink()
    house.sent.clear()
    house.tap(f"HEARTH_APPROVE_{key}")
    assert "hearthbeat · permission slip" in [m["title"] for m in house.sent] and not house.titled("draft")


def test_an_event_shows_all_of_it_by_the_familys_clock(house):
    event = dict(DINNER, start_iso="2027-03-05T01:00:00+00:00", end_iso="2027-03-05T02:00:00+00:00", why="At [[P_GRANDMA]]'s")
    for title, asked in (("Dinner", True), ("D" * 5000, False)):
        house.sent.clear()
        key = _add(house, title[:3], **{**event, "title": title}, sensitive=True)
        house.db[poller.SLIPS][key] = {"status": "pending", "action_id": key}
        house.db[poller.ACTIONS][key]["status"] = "awaiting_approval"
        house.cycle(2)
        [message] = house.sent
        assert ("actions" in message.get("data", {})) is asked and len(message["message"]) < 750
        assert not asked or "Thursday March 04 at 17:00" in message["message"] and "At Grandma Pat's" in message["message"]


def test_a_disk_that_fills_up_does_not_repeat_a_note(house, monkeypatch):
    outbox.add_note("Something.")
    monkeypatch.setattr(poller, "_said_broken", False)
    monkeypatch.setattr(outbox.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    house.cycle(6)
    assert len(house.sent) == 1


@pytest.mark.parametrize("content", ['{"actions": {"b": 5}, "notes": []}', '{"actions": {}, "notes": ["x"]}'])
def test_a_broken_record_is_said_once_each_time(house, monkeypatch, content):
    monkeypatch.setattr(poller, "_said_broken", False)
    house.queue()
    for _ in range(2):
        config.OUTBOX_PATH.write_text(content)
        house.lost_after = "hearthbeat"
        house.cycle(5)
        house.lost_after = None
        config.OUTBOX_PATH.unlink()
        house.cycle(1)
    assert len([m for m in house.sent if "stopped sending" in m["message"]]) == 2


def test_an_answer_that_is_not_json_is_still_done(monkeypatch):
    from house import ha
    monkeypatch.setattr(config, "SAVE_ONLY", False)
    monkeypatch.setattr(ha, "_request", lambda *a, **k: httpx.Response(200, text="<html>", request=REQUEST))
    assert ha.call_service("notify", "x", {}) == []


def test_a_slip_without_its_action_id_does_not_block_the_next_tap(house):
    first, second = house.message(), house.message("Two")
    del house.db[poller.SLIPS][first]["action_id"]
    house.tap(f"HEARTH_DENY_{first}")
    house.tap(f"HEARTH_APPROVE_{second}")
    assert (house.status(first), house.status(second)) == ("denied", "done")


# ---- the cloud's word is not the lead's -------------------------------------

@pytest.mark.parametrize("via", ["ha_mobile", "console", "judge_auto"])
def test_a_yes_that_only_the_cloud_wrote_sends_nothing(house, via):
    key = house.message("Dinner at 7?")
    house.db[poller.SLIPS][key].update(status="approved", decided_via=via)
    house.db[poller.ACTIONS][key]["status"] = "approved"
    house.sent.clear()
    house.cycle(3)
    assert not house.titled("draft")
    if via == "judge_auto":
        assert house.status(key) == "refused_by_house" and house.sent == []
    else:
        assert [m["title"] for m in house.sent] == ["hearthbeat · permission slip"]
        house.tap(f"HEARTH_APPROVE_{key}")
        assert house.titled("draft")


def test_the_web_yes_counts_only_if_the_house_is_set_to_take_it(house, monkeypatch):
    monkeypatch.setattr(config, "ACCEPT_WEB_APPROVAL", True)
    key = house.message()
    poller._decide(key, True, "console")
    house.cycle(1)
    assert house.titled("draft") and house.status(key) == "done"


def test_a_claim_does_not_name_this_computer():
    import socket
    from unittest.mock import MagicMock
    ref, tx = MagicMock(), MagicMock(_read_only=False, _max_attempts=1, _id=b"x")
    ref.get.return_value.to_dict.return_value = {"status": "approved"}
    real, poller.db = poller.db, lambda: MagicMock(transaction=lambda: tx)
    try:
        assert poller._claim(ref)
    finally:
        poller.db = real
    [call] = tx.update.call_args_list
    assert call.args[1]["claimed_by"] == "house" and socket.gethostname() not in str(call)


# ---- a yes is for one message, and a No is the last word --------------------

def _forge(house, key, **action):
    """What a cloud that was broken into could write."""
    house.db[poller.SLIPS][key].update(status="approved", decided_via="ha_mobile")
    house.db[poller.ACTIONS][key]["status"] = "approved"
    house.db[poller.ACTIONS][key]["action"].update(action)


def test_a_yes_cannot_be_moved_to_another_message(house):
    refused, other = house.message("Wire 500 to Bob"), house.message("Dinner at 7?")
    house.tap(f"HEARTH_DENY_{refused}")
    house.db[poller.SLIPS][other]["action_id"] = refused
    house.tap(f"HEARTH_APPROVE_{other}")
    _forge(house, refused)
    house.sent.clear()
    house.cycle(3)
    assert not any("Bob" in m["message"] for m in house.titled("draft"))


def test_a_button_carries_enough_of_the_wording_and_fits_the_helper(house):
    house.message()
    ids = [b.partition("~") for b in house.buttons]
    assert ids and all(len(seen) == 32 for _, _, seen in ids)
    from app.dispatcher import _action_id
    longest = _action_id("2027-03-03-manual-123456", {"action_type": "notify_family_member"})
    assert len(f"{poller.APPROVE_PREFIX}{longest}~{'0' * 32}") <= 100


def test_the_newest_answer_counts_while_nothing_went_out(house):
    key = house.message("Dinner at 7?")
    yes = next(b for b in house.buttons if b.startswith(poller.APPROVE_PREFIX))
    house.phone_down = httpx.ConnectError("off")
    house.tap(yes)
    assert house.status(key) == "approved" and outbox.state(key) == outbox.WAITING
    house.tap(f"HEARTH_DENY_{key}")
    house.phone_down = None
    house.now += timedelta(hours=1)
    house.cycle(3)
    assert house.status(key) == "denied" and not house.titled("draft")
    _forge(house, key)
    house.cycle(3)
    assert not house.titled("draft")


def test_a_no_that_is_too_late_is_answered(house):
    key = house.message("Dinner at 7?")
    house.tap(f"HEARTH_APPROVE_{key}")
    assert len(house.titled("draft")) == 1
    house.tap(f"HEARTH_DENY_{key}")
    house.cycle()
    assert any("came too late" in m["message"] for m in house.sent)
    assert house.status(key) == "done" and len(house.titled("draft")) == 1


def test_an_old_yes_does_not_come_back(house):
    key = house.message("A")
    outbox.yes(key, house.now)
    action = dict(house.db[poller.ACTIONS][key]["action"])
    assert outbox.said_yes(key, action)
    outbox.asking(key, {**action, "message": "B"}, house.now)       # another question
    outbox.asking(key, action, house.now)
    assert not outbox.said_yes(key, action)
    for forget in (lambda: poller._expire(key), lambda: poller._refuse(key, action, ["too_old"], False)):
        outbox.yes(key, house.now)
        assert outbox.said_yes(key, action)
        forget()
        assert not outbox.said_yes(key, action)


def test_a_phone_yes_counts_after_a_web_yes(house):
    key = house.message("Dinner at 7?")
    house.db[poller.SLIPS][key].update(status="approved", decided_via="console")
    house.db[poller.ACTIONS][key]["status"] = "approved"
    house.tap(f"HEARTH_APPROVE_{key}")
    assert house.status(key) == "done" and len(house.titled("draft")) == 1


@pytest.mark.parametrize("status, marked", [("pending", True), ("denied", False), ("approved", False)])
def test_a_web_answer_is_not_written_over(monkeypatch, status, marked):
    from unittest.mock import MagicMock
    ref, tx = MagicMock(), MagicMock(_read_only=False, _max_attempts=1, _id=b"x")
    ref.get.return_value.to_dict.return_value = {"status": status}
    monkeypatch.setattr(poller, "db", lambda: MagicMock(transaction=lambda: tx))
    assert poller._mark_notified(ref) is marked and tx.update.called is marked


def test_the_cloud_cannot_make_an_old_yes_new(house):
    key = house.message("Dinner tonight at 7?")
    house.phone_down = httpx.ConnectError("off")
    house.tap(f"HEARTH_APPROVE_{key}")
    house.phone_down = None
    house.now += timedelta(days=1)
    house.db[poller.ACTIONS][key]["run_id"] = f"{house.now:%Y-%m-%d}"
    house.cycle(3)
    assert house.status(key) == "refused_by_house" and not house.titled("draft")


def test_what_may_have_gone_out_is_never_called_done(house):
    key = house.message("Dinner at 7?")
    house.lost_after = "draft"
    house.tap(f"HEARTH_APPROVE_{key}")
    house.lost_after = None
    assert house.status(key) == "unsure" and outbox.state(key) == outbox.UNSURE
    house.db[poller.ACTIONS][key]["status"] = "approved"        # the cloud never heard it, and asks again
    house.cycle(2)
    assert house.status(key) == "unsure" and house.db[poller.ACTIONS][key]["result"] == "not_confirmed"
    assert len(house.titled("draft")) == 1
    house.tap(f"HEARTH_DENY_{key}")
    house.cycle()
    assert any("may have already gone out" in m["message"] for m in house.sent)


def test_an_event_that_is_still_ahead_is_never_made_twice(house, monkeypatch):
    calls = []
    monkeypatch.setattr(poller.ha, "call_service", lambda domain, *a: calls.append(domain))
    _add(house, **DINNER, start_iso="2027-04-10T17:00:00", end_iso="2027-04-10T18:00:00")
    house.cycle(1)
    house.now += timedelta(days=20)
    outbox.sent("something else", house.now)
    house.db[poller.ACTIONS]["b"]["status"] = "approved"        # the cloud never heard that it was done
    house.cycle(1)
    assert calls.count("calendar") == 1 and house.status("b") == "done"
    outbox.sent("much later", house.now + timedelta(days=60))
    assert outbox.state("b") == ""
