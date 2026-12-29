"""Mission Control run-window belt filter — FAIL-CLOSED semantics: the exact
run_id equality filter lives in the Firestore queries (app/server.py
missioncontrol()); this belt additionally requires every displayed row to sit
inside the run's own server-timestamp window, with only a disclosed ±10s
clock-skew tolerance. Missing timestamps show nothing."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import server
from app.server import _within_run_window

T0 = datetime(2026, 8, 31, 13, 45, tzinfo=timezone.utc)
T_END = T0 + timedelta(minutes=3)


def _doc(offset_s):
    return {"created_at": T0 + timedelta(seconds=offset_s)}


def test_row_inside_window_shown():
    assert _within_run_window(_doc(30), T0, T_END)


def test_row_before_window_hidden():
    assert not _within_run_window(_doc(-11), T0, T_END)


def test_row_after_window_hidden():
    assert not _within_run_window(_doc(180 + 11), T0, T_END)


def test_exact_boundaries_with_disclosed_skew():
    assert _within_run_window(_doc(-10), T0, T_END)       # start - 10s: allowed
    assert _within_run_window(_doc(180 + 10), T0, T_END)  # end + 10s: allowed
    assert not _within_run_window(_doc(-10.5), T0, T_END)
    assert not _within_run_window(_doc(190.5), T0, T_END)


def test_running_run_uses_now_as_end():
    now = datetime.now(timezone.utc)
    assert _within_run_window({"created_at": now - timedelta(seconds=10)},
                              now - timedelta(minutes=5), None)
    assert not _within_run_window({"created_at": now - timedelta(minutes=10)},
                                  now - timedelta(minutes=5), None)


def test_missing_timestamps_fail_closed():
    assert not _within_run_window({}, T0, T_END)          # row without created_at
    assert not _within_run_window(_doc(0), None, None)    # run without started_at
    assert not _within_run_window({}, None, None)


# ---- provenance badge -------------------------------------------------------

def test_pure_scheduled_run_renders_green():
    from app.server import _provenance_badge
    label, cls, by = _provenance_badge(
        {"trigger_source": "scheduled", "triggered_by": "sa@x",
         "current_trigger_source": "scheduled", "current_triggered_by": "sa@x"})
    assert (label, cls, by) == ("scheduled", "scheduled", "sa@x")


def test_manual_resume_renders_mixed_never_scheduled_only():
    from app.server import _provenance_badge
    label, cls, by = _provenance_badge(
        {"trigger_source": "scheduled", "triggered_by": "sa@x", "attempt": 2,
         "current_trigger_source": "manual", "current_triggered_by": "operator"})
    assert "scheduled initial" in label and "manual resume" in label and "2" in label
    assert cls == "manual"           # the green class is unreachable when mixed
    assert by == "sa@x → operator"


def test_manual_only_run_renders_manual():
    from app.server import _provenance_badge
    label, cls, _ = _provenance_badge(
        {"trigger_source": "manual", "triggered_by": "op"})
    assert (label, cls) == ("manual", "manual")


def test_scheduled_manual_scheduled_renders_mixed_chain():
    from app.server import _provenance_badge
    doc = {
        "trigger_source": "scheduled", "triggered_by": "sa@x", "attempt": 3,
        "current_trigger_source": "scheduled", "current_triggered_by": "sa@x",
        "attempt_history": [
            {"attempt": 1, "source": "scheduled", "principal": "sa@x"},
            {"attempt": 2, "source": "manual", "principal": "operator"},
            {"attempt": 3, "source": "scheduled", "principal": "sa@x"},
        ]
    }
    label, cls, by = _provenance_badge(doc)
    assert label == "scheduled → manual → scheduled (attempt 3)"
    assert cls == "manual"  # mixed provenance MUST NOT be green scheduled
    assert by == "sa@x → operator → sa@x"


def test_pure_scheduled_with_history_renders_green():
    from app.server import _provenance_badge
    doc = {
        "trigger_source": "scheduled", "triggered_by": "sa@x", "attempt": 2,
        "current_trigger_source": "scheduled", "current_triggered_by": "sa@x",
        "attempt_history": [
            {"attempt": 1, "source": "scheduled", "principal": "sa@x"},
            {"attempt": 2, "source": "scheduled", "principal": "sa@x"},
        ]
    }
    label, cls, by = _provenance_badge(doc)
    assert label == "scheduled"
    assert cls == "scheduled"
    assert by == "sa@x"


# ---- what anyone can open says nothing about the day ------------------------

SECRET = ("nobody is home until 6", "doctor at 9", "Can we move dinner", "P_GRANDMA", "because of the doctor",
          "front_door_unlock", "sneaky")


@pytest.fixture()
def page(monkeypatch):
    now = datetime.now(timezone.utc)
    action = {"created_at": now, "status": "done", "sensitive": True, "action": {
        "action_type": "notify_family_member", "entity": "[[P_GRANDMA]]", "why": "because of the doctor"}}
    rows = {
        server.RUNS: {"started_at": now, "status": "done", "summary": "nobody is home until 6",
                      "briefing_md": "[[P_KID1]] sees the doctor at 9", "stage_status": {"plan": "done"},
                      "egress": {"checks": 11}, "denials": [
                          {"rule": "unlisted_action_type:front_door_unlock", "stage": "loop", "detail": "sneaky"}]},
        server.ACTIONS: [action, {**action, "action": {**action["action"], "action_type": "sneaky"}, "status": "sneaky"}],
        server.SLIPS: [{"created_at": now, "action_type": "notify_family_member", "target": "[[P_GRANDMA]]",
                        "status": "approved", "message": "Can we move dinner tonight?"}]}

    class Row:
        id, exists = "x", True

        def __init__(self, data):
            self.data = data

        def to_dict(self):
            return self.data

        def get(self):
            return self

    monkeypatch.setattr(server, "db", lambda: SimpleNamespace(collection=lambda name: SimpleNamespace(
        document=lambda key: Row(rows[name]),
        where=lambda *a: SimpleNamespace(get=lambda: [Row(r) for r in rows[name]]))))
    monkeypatch.setattr(server, "is_simulated", lambda: False)
    monkeypatch.setenv("HEARTH_VIEW_PASSWORD", "pässword")
    return TestClient(server.api)


@pytest.mark.parametrize("query", ["", "?run=2026-08-31", "?run=2026-08-31&full=1"])
def test_the_public_page_shows_counts_only(page, query):
    text = page.get(f"/missioncontrol{query}").text
    assert not [word for word in SECRET if word in text]
    for said in ("notify_family_member</td><td>done</td><td>1", "other</td><td>other</td><td>1",
                 "notify_family_member</td><td>approved</td><td>1", "unlisted_action_type</td><td>loop", "<b>11</b>"):
        assert said in text


def test_the_full_page_needs_the_password(page, monkeypatch):
    full = "/missioncontrol/full"
    for auth in (None, ("", ""), ("me", "wrong"), ("pässword", "")):
        answer = page.get(full, auth=auth)
        assert answer.status_code == 401 and "Basic" in answer.headers["www-authenticate"]
        assert not [word for word in SECRET if word in answer.text]
    for bad in ("Basic !!!", "Basic", "Bearer x", "Basic /////w=="):
        assert page.get(full, headers={"authorization": bad}).status_code == 401
    answer = page.get(full, auth=("me", "pässword"))
    assert "nobody is home until 6" in answer.text and answer.headers["cache-control"] == "no-store"
    monkeypatch.setenv("HEARTH_VIEW_PASSWORD", "")
    assert page.get(full, auth=("me", "")).status_code == 401           # not set: nobody gets in


def test_judge_mode_still_shows_its_made_up_day(page, monkeypatch):
    monkeypatch.setattr(server, "is_simulated", lambda: True)
    assert "nobody is home until 6" in page.get("/missioncontrol").text


# ---- a decision is made once ------------------------------------------------

@pytest.mark.parametrize("before, code", [("pending", 200), ("notified", 200), ("denied", 409), ("approved", 409),
                                          ("expired", 409), ("done", 409)])
def test_the_web_answer_counts_only_while_the_question_is_open(monkeypatch, before, code):
    slip, action, changes = {"status": before, "action_id": "a"}, {"status": "as it was"}, []

    class Ref:
        exists = True

        def __init__(self, row):
            self.row = row

        def get(self, transaction=None):
            return self

        def to_dict(self):
            return dict(self.row)

    class Tx:
        def update(self, ref, change):
            ref.row.update(change)
            changes.append(change)

    monkeypatch.setattr(server.firestore, "transactional", lambda f: f)
    monkeypatch.setattr(server, "is_simulated", lambda: False)
    monkeypatch.setenv("HEARTH_TRIGGER_TOKEN", "t")
    monkeypatch.setattr(server, "db", lambda: SimpleNamespace(transaction=Tx, collection=lambda name: SimpleNamespace(
        document=lambda key: Ref(slip if name == server.SLIPS else action))))
    client = TestClient(server.api)
    assert client.get("/slip/a/approve").status_code == 403
    assert client.get("/slip/a/approve", headers={"x-hearth-token": "t"}).status_code == code
    assert action["status"] == ("approved" if code == 200 else "as it was") and bool(changes) is (code == 200)
    assert client.get("/slip/a/approve", headers={"x-hearth-token": "t"}).status_code == 409        # and not twice
