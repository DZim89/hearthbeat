"""Reading the calendar on the wall, with a made-up picture and a made-up family. The model's part is
played by a list of what stands on the picture, so what is tested is everything around it."""

import json
import re
import shutil
from datetime import date, time, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import yaml

from house import board, config, ha, privacy_gateway, wall_calendar
from house.wall_calendar import Box, Entry, Unclear, first_day, interpret, understand

ROOT = Path(__file__).parent.parent
PHOTO = ROOT / "fixtures" / "wall_calendar.jpg"
TODAY = date(2027, 3, 3)
START = date(2027, 2, 28)
# What stands on fixtures/wall_calendar.jpg, by day. Three days have a black cross over them.
WRITTEN = {
    date(2027, 2, 28): ["11-7"], date(2027, 3, 2): ["7-11"], date(2027, 3, 4): ["12-7"], date(2027, 3, 9): ["7-11"],
    date(2027, 3, 10): ["BOOK FAIR"], date(2027, 3, 13): ["11-10"], date(2027, 3, 15): ["NO SCHOOL"], date(2027, 3, 17): ["R.ORTHO @ 2"],
    date(2027, 3, 18): ["12-7"], date(2027, 3, 23): ["7-11"], date(2027, 3, 25): ["S.DENTIST @ 4"], date(2027, 3, 30): ["Q.ORTHO @ 10"],
    date(2027, 4, 1): ["2-10"],
}
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg opens the photo")


@pytest.fixture()
def rules(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "WALL_RULES_PATH", ROOT / "fixtures" / "wall_calendar.fixture.yaml")
    monkeypatch.setattr(config, "WALL_DIR", tmp_path / "wall")
    monkeypatch.setattr(config, "SAVE_ONLY", False)
    return wall_calendar.load_rules()


# ---- finding the days on the photo ------------------------------------------

def _drawn_grid(rows, bend=0.0):
    """A pale table on a grey wall, seen from an angle, without any picture library."""
    w, h = 1000, 750
    pixels = bytearray([200] * (w * h))
    corners = [(80.0, 170.0), (900.0, 130.0), (860.0, 690.0), (130.0, 640.0)]
    view = board._fit(list(zip([(0, 0), (1, 0), (1, 1), (0, 1)], corners, strict=True)))
    lines = [((i / 7, -0.1), (i / 7, 1)) for i in range(8)] + [((0, j / rows), (1, j / rows)) for j in range(rows + 1)] + [((0, -0.1), (1, -0.1))]
    for (u0, v0), (u1, v1) in lines:
        for k in range(3000):
            x, y = board.see(view, u0 + (u1 - u0) * k / 2999, v0 + (v1 - v0) * k / 2999)
            for dx in (0, 1):
                pixels[round(y) * w + round(x) + dx] = 150
                pixels[(round(y) + dx) * w + round(x)] = 150
    return board.Grey(w, h, bytes(pixels)), corners


@pytest.mark.parametrize("rows", [4, 5, 6])
def test_the_table_is_found(rows):
    grey, corners = _drawn_grid(rows)
    view, found = board.find(grey)
    assert found == rows
    for at, want in zip(board.CORNERS, corners, strict=True):
        got = board.see(view, *at)
        assert abs(got[0] - want[0]) < 4 and abs(got[1] - want[1]) < 4


def test_without_a_table_there_is_no_reading():
    with pytest.raises(board.NoTable):
        board.find(board.Grey(1000, 750, bytes([200] * 750_000)))


@needs_ffmpeg
def test_a_file_that_is_no_photo(tmp_path):
    (tmp_path / "a.jpg").write_text("hello", encoding="utf-8")
    with pytest.raises(board.NoTable, match="could not be opened"):
        board.open_grey(tmp_path / "a.jpg")


def test_only_boxes_that_stand_out_are_drawn_ones():
    none = [0.0] * 30
    assert board.drawn([*none, 2.1, 1.5, 0, 0, 0]).count(True) == 2             # two alike, and nothing on the rest
    assert board.drawn([*none, 10.0, 9.8, 1.5, 1.7, 3.0]) == [False] * 30 + [True, True, False, False, False]
    assert not any(board.drawn([2.0, 2.1, 1.9, 2.2] * 8 + none[:3]))            # printed around every number
    assert not any(board.drawn(none))


# ---- the made-up picture ----------------------------------------------------

@pytest.fixture()
def model(monkeypatch):
    """Answers in the order in which the pictures of the days come."""
    asked = []

    def answer(prompt, max_tokens, picture, model, timeout):
        asked.append(picture)
        day = START + timedelta(days=len(asked) - 1)
        number = "27" if day == date(2027, 3, 21) else str(day.day)     # one is read wrongly, as it happens
        return "```json\n" + json.dumps({"number": number, "entries": WRITTEN.get(day, [])}) + "\n```"
    monkeypatch.setattr(wall_calendar, "ollama_generate", answer)
    return asked


@needs_ffmpeg
def test_the_made_up_calendar_is_read(rules, model, capsys):
    reading = wall_calendar.read(PHOTO, TODAY)
    assert (reading["first"], reading["last"]) == ("2027-02-28", "2027-04-03") and len(model) == 35
    assert [(r["day"], r["title"], r.get("from"), r.get("to")) for r in reading["entries"]] == [
        ("2027-02-28", "Casey works", "11:00", "19:00"), ("2027-03-02", "Casey works", "07:00", "11:00"),
        ("2027-03-04", "Casey works", "12:00", "19:00"), ("2027-03-05", "Payday", None, None), ("2027-03-09", "Casey works", "07:00", "11:00"),
        ("2027-03-10", "Book fair", None, None), ("2027-03-13", "Casey works", "11:00", "22:00"), ("2027-03-15", "No school", None, None),
        ("2027-03-18", "Casey works", "12:00", "19:00"), ("2027-03-19", "Payday", None, None), ("2027-03-23", "Casey works", "07:00", "11:00"),
        ("2027-03-25", "Sam: dentist", "16:00", "17:00"), ("2027-04-01", "Casey works", "14:00", "22:00")]
    line, unknown = reading["questions"][:2]
    assert line == "\"R.ORTHO @ 2\" stands on the line between March 17 and March 24. Which day is it?"
    assert unknown.startswith("Tuesday, March 30: whose is \"Q.ORTHO @ 10\"?")
    out = capsys.readouterr().out
    assert "13 entries, 13 new, 0 gone" in out and not re.search("Casey|Sam|dentist|ORTHO", out)


@needs_ffmpeg
def test_every_day_is_cut_out_and_no_picture_stays(rules, model, monkeypatch, tmp_path):
    monkeypatch.setattr(board.tempfile, "tempdir", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    wall_calendar.read(PHOTO, TODAY)
    assert all(p.startswith(b"\x89PNG") for p in model) and len(set(model)) == 35
    assert list((tmp_path / "t").iterdir()) == []
    assert [p.name for p in (tmp_path / "wall").iterdir()] == ["reading.yaml"]


@pytest.mark.parametrize("answer", ["", "I see a calendar.", "[]", '{"number": "3"}', '{"number": "3", "entries": "7-11"}', '{"number": "3", "entries": [7]}'])
def test_an_answer_of_the_wrong_form_is_asked_for_once_more(monkeypatch, answer):
    monkeypatch.setattr(wall_calendar, "ollama_generate", call := MagicMock(side_effect=[answer, '{"number": "3", "entries": []}']))
    assert wall_calendar._ask(wall_calendar.DAY_PROMPT, b"x", wall_calendar._day) == ("3", ())
    call.side_effect = [answer, answer]
    with pytest.raises(Unclear, match="no answer that I can use"):
        wall_calendar._ask(wall_calendar.DAY_PROMPT, b"x", wall_calendar._day)


def test_the_photo_goes_to_the_house_only(monkeypatch):
    monkeypatch.setattr(httpx, "post", post := MagicMock())
    monkeypatch.setattr(config, "MODEL_MAY_BE_OUTSIDE", False)
    monkeypatch.setattr(config, "OLLAMA_BASE", "http://8.8.8.8:11434")
    with pytest.raises(privacy_gateway.NotReachable):
        privacy_gateway.ollama_generate("x", picture=b"photo", model="gemma4")
    assert not post.called
    monkeypatch.setattr(config, "OLLAMA_BASE", "http://127.0.0.1:11434")
    post.return_value.json.return_value = {"response": "ok"}
    assert privacy_gateway.ollama_generate("x", picture=b"photo", model="gemma4", timeout=600) == "ok"
    sent = post.call_args.kwargs
    assert sent["json"]["images"] == ["cGhvdG8="] and sent["json"]["model"] == "gemma4" and sent["timeout"] == 600
    privacy_gateway.ollama_generate("x")
    assert "images" not in post.call_args.kwargs["json"] and post.call_args.kwargs["json"]["model"] == config.GEMMA_MODEL


# ---- which day is which -----------------------------------------------------

def _boxes(start, days=35, wrong=(), **more):
    return [Box("8" if i in wrong else str((start + timedelta(days=i)).day), tuple(more.get(f"d{i}", ()))) for i in range(days)]


@pytest.mark.parametrize("start, today", [
    (date(2026, 12, 27), date(2026, 12, 29)), (date(2027, 1, 31), date(2027, 2, 14)), (date(2027, 2, 28), date(2027, 3, 3)),
    (date(2028, 2, 27), date(2028, 2, 20)), (date(2027, 3, 1), date(2027, 3, 31)),        # the last: weeks from Monday
])
def test_the_month_comes_from_all_numbers_together(start, today):
    assert first_day(_boxes(start), today) == start
    assert first_day(_boxes(start, wrong=(0, 3, 11, 12, 20, 33)), today) == start         # some are always read wrongly


def test_empty_boxes_before_the_first():
    march = [Box("", ())] + _boxes(date(2027, 3, 1), 31) + [Box("", ())] * 3
    assert first_day(march, TODAY) == date(2027, 2, 28)


def test_too_few_or_unclear_numbers_are_no_month():
    with pytest.raises(Unclear, match="enough of the day numbers"):
        first_day([Box("", ())] * 20 + _boxes(START, 15), TODAY)
    with pytest.raises(Unclear, match="enough of the day numbers"):
        first_day(_boxes(START, wrong=range(0, 35, 2)), TODAY)
    with pytest.raises(Unclear, match="more than one month"):       # 1 to 28 from a Monday is February and March alike
        first_day(_boxes(date(2027, 2, 1), 28), date(2027, 2, 20))


# ---- what an entry means ----------------------------------------------------

DAY = date(2027, 3, 10)


@pytest.mark.parametrize("written, start, end", [
    ("7-11", (7, 0), (11, 0)), ("12-7", (12, 0), (19, 0)), ("11-10", (11, 0), (22, 0)), ("2-10", (14, 0), (22, 0)), ("1 - 9", (13, 0), (21, 0)),
    ("9:30-5", (9, 30), (17, 0)), ("7a-3p", (7, 0), (15, 0)), ("6pm-11pm", (18, 0), (23, 0)), ("10–6", (10, 0), (18, 0)), ("8 to 4", (8, 0), (16, 0)),
])
def test_a_time_range_is_always_work(rules, written, start, end):
    assert understand(DAY, written, rules) == Entry(DAY, "Casey works", written, time(*start), time(*end))


@pytest.mark.parametrize("written, title, start", [
    ("R.ORTHO @ 2", "Riley: ortho", 14), ("R ORTHO@2", "Riley: ortho", 14), ("RORTHO @ 2", "Riley: ortho", 14), ("s. dentist", "Sam: dentist", None),
    ("NO SCHOOL", "No school", None), ("Ski trip for Riley", "Ski trip for Riley", None), ("Party at 5", "Party", 17), ("BREAKFAST @ 8", "Breakfast", 8),
    ("Soccer 7-11 store", "Soccer 7-11 store", None),
])
def test_everything_else_is_something_to_do(rules, written, title, start):
    got = understand(DAY, written, rules)
    assert isinstance(got, Entry) and (got.title, got.start) == (title, time(start) if start else None)


@pytest.mark.parametrize("written, asks", [
    ("Q.ORTHO @ 10", "I don't know the Q yet"), ("BOOK FA?R", "What does it say?"), ("X", "what does \"X\" mean?"), ("10", "what does \"10\" mean?"),
    ("25-3", "not a time range"), ("@ 4", "and when?"), ("5-5:75", "not a time range"),
])
def test_what_is_not_clear_is_a_question(rules, written, asks):
    got = understand(DAY, written, rules)
    assert isinstance(got, str) and got.startswith("Wednesday, March 10: ") and asks in got


def test_an_answer_is_not_asked_for_again(rules):
    known = wall_calendar.Rules("Casey", means={"q.ortho @ 10": "x", "xx": ""})
    assert understand(DAY, "XX", rules) == ""
    known = wall_calendar.Rules("Casey", means={wall_calendar._plain("H.B.!"): "Half birthday"})
    assert understand(DAY, "H.B.!", known) == Entry(DAY, "Half birthday", "H.B.!")
    assert "whose hours" in understand(DAY, "7-11", wall_calendar.Rules(""))


def test_a_box_without_a_meaning_is_a_question():
    boxes = _boxes(START)
    boxes[5] = Box("5", (), boxed=True)
    _, entries, questions = interpret(boxes, TODAY, wall_calendar.Rules("Casey"))
    assert entries == [] and questions == ["Friday, March 5: what does the box around the number mean?"]


@pytest.mark.parametrize("text", ["work: Casey", "initials: [R]", "worker: 5", "[a]"])
def test_a_mistake_in_the_rules_is_said(monkeypatch, tmp_path, text):
    (tmp_path / "w.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(config, "WALL_RULES_PATH", tmp_path / "w.yaml")
    with pytest.raises(ValueError, match="wrong form"):
        wall_calendar.load_rules()
    monkeypatch.setattr(config, "WALL_RULES_PATH", tmp_path / "none.yaml")
    with pytest.raises(Unclear, match="no rules"):
        wall_calendar.load_rules()


# ---- adding what a person has checked ---------------------------------------

@pytest.fixture()
def home(rules, monkeypatch):
    """Home Assistant with a family calendar that really gets what is added."""
    calendar, there = [], {config.CALENDAR_ENTITY}

    def call(domain, service, data):
        assert (domain, service, data["entity_id"]) == ("calendar", "create_event", config.CALENDAR_ENTITY)
        kind = "dateTime" if "start_date_time" in data else "date"
        calendar.append({"summary": data["summary"], "start": {kind: data.get("start_date_time") or data["start_date"]}})
    monkeypatch.setattr(ha, "get_states", lambda: [{"entity_id": e} for e in there])
    monkeypatch.setattr(ha, "get_calendar_events", lambda entity, start, end: list(calendar))
    monkeypatch.setattr(ha, "call_service", call)
    return calendar, there


def _reading(*entries, questions=()):
    rows = [{"day": d, "title": t, "written": w, **({"from": a, "to": b} if a else {})} for d, t, w, a, b in entries]
    before = wall_calendar._load("checked.yaml").get("entries") or []
    first, last = START, date(2027, 4, 3)
    wall_calendar._write("reading.yaml", {"first": first.isoformat(), "last": last.isoformat(), "questions": list(questions),
                                          **wall_calendar.compare(rows, before, first, last), "entries": rows})


WORK = ("2027-03-09", "Casey works", "7-11", "07:00", "11:00")
FAIR = ("2027-03-10", "Book fair", "BOOK FAIR", None, None)


def test_what_was_checked_is_added_once(home):
    calendar, _ = home
    _reading(WORK, FAIR)
    assert wall_calendar.add() == (2, 0)
    assert calendar == [{"summary": "Casey works", "start": {"dateTime": "2027-03-09T07:00:00-08:00"}}, {"summary": "Book fair", "start": {"date": "2027-03-10"}}]
    assert wall_calendar.add() == (0, 0)
    _reading(WORK, FAIR)                                            # the same board, photographed again
    assert wall_calendar.add() == (0, 0) and len(calendar) == 2


def test_what_stands_on_the_calendar_already_is_not_added(home):
    calendar, _ = home
    calendar += [{"summary": "casey  works", "start": {"dateTime": "2027-03-09T15:00:00+00:00"}},      # 7 AM at home
                 {"summary": "Book fair", "start": {"dateTime": "2027-03-10T09:00:00-08:00"}}]          # another entry: it has a time
    _reading(WORK, FAIR)
    assert wall_calendar.add() == (1, 1) and len(calendar) == 3


def test_a_change_on_the_wall_shows_and_only_the_new_part_is_added(home, capsys):
    calendar, _ = home
    _reading(WORK, FAIR)
    wall_calendar.add()
    later = ("2027-03-09", "Casey works", "12-7", "12:00", "19:00")
    _reading(later, FAIR)
    reading = wall_calendar._load("reading.yaml")
    assert [r["written"] for r in reading["new"]] == ["12-7"] and [r["written"] for r in reading["gone"]] == ["7-11"]
    wall_calendar.main(["--add"])
    assert "no longer on the wall, please delete it yourself: 2027-03-09 Casey works" in capsys.readouterr().out
    assert len(calendar) == 3
    _reading(later, FAIR)
    assert wall_calendar._load("reading.yaml")["gone"] == []        # said once


def test_a_correction_by_hand_counts(home):
    _reading(("2027-03-10", "Book fair", "BOOK FAIR", "09:00", "10:00"))
    path = config.WALL_DIR / "reading.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("Book fair", "Book fair at school").replace("'2027-03-10'", "2027-03-11"), encoding="utf-8")
    assert wall_calendar.add() == (1, 0)
    assert home[0][0]["summary"] == "Book fair at school" and home[0][0]["start"]["dateTime"].startswith("2027-03-11T09:00")


def test_an_answer_written_by_hand_stays(home, rules):
    """The entry on the line gets its day from a person. The next photo of the same board does not ask again."""
    boxes = [Box(str((START + timedelta(days=i)).day), ("R.ORTHO @ 2",) if i == 17 else (), on_the_line=i == 17) for i in range(35)]
    assert "Which day is it?" in interpret(boxes, TODAY, rules)[2][0]
    _reading(FAIR)
    path = config.WALL_DIR / "reading.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("\nentries:\n", "\nentries:\n- {day: 2027-03-24, title: 'Riley: ortho', written: R.ORTHO @ 2, from: 14:00, to: 15:00}\n"), encoding="utf-8")
    assert wall_calendar.add() == (2, 0)
    assert home[0][0]["start"]["dateTime"] == "2027-03-24T14:00:00-07:00"
    checked = wall_calendar._load("checked.yaml")["entries"]
    _, entries, questions = interpret(boxes, TODAY, rules, checked)
    assert questions == [] and [e.row() for e in entries] == [r for r in checked if r["title"] == "Riley: ortho"]


@pytest.mark.parametrize("entry", ["{title: x}", "{day: soon, title: x}", "{day: 2027-03-24, title: x, from: noon}", "just words"])
def test_a_slip_by_hand_is_said_before_anything_is_added(home, entry):
    _reading(FAIR)
    path = config.WALL_DIR / "reading.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("\nentries:\n", f"\nentries:\n- {entry}\n"), encoding="utf-8")
    with pytest.raises(Unclear, match="wrong form"):
        wall_calendar.add()
    assert home[0] == []


def test_a_break_in_the_middle_adds_nothing_twice(home, monkeypatch):
    calendar, _ = home
    call, left = ha.call_service, [1]

    def breaks(*args):
        if not left:
            raise httpx.ConnectError("x")
        left.pop()
        call(*args)
    monkeypatch.setattr(ha, "call_service", breaks)
    _reading(WORK, FAIR)
    with pytest.raises(httpx.ConnectError):
        wall_calendar.add()
    monkeypatch.setattr(ha, "call_service", call)
    monkeypatch.setattr(ha, "get_calendar_events", lambda *a: [])   # even if the calendar is slow to show it
    assert wall_calendar.add() == (1, 0) and len(calendar) == 2


def test_nothing_is_added_blindly(home, monkeypatch):
    calendar, there = home
    with pytest.raises(Unclear, match="no reading"):
        wall_calendar.add()
    _reading(WORK)
    there.clear()
    with pytest.raises(RuntimeError, match="does not have the family calendar"):
        wall_calendar.add()
    there.add(config.CALENDAR_ENTITY)
    monkeypatch.setattr(ha, "get_calendar_events", MagicMock(side_effect=httpx.ConnectError("x")))
    with pytest.raises(httpx.ConnectError):
        wall_calendar.add()
    assert calendar == [] and not (config.WALL_DIR / "checked.yaml").exists()


def test_save_only_remembers_nothing_as_added(home, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SAVE_ONLY", True)
    monkeypatch.setattr(ha, "call_service", MagicMock(return_value=[]))
    _reading(WORK)
    wall_calendar.add()
    assert not (config.WALL_DIR / "checked.yaml").exists()


def test_other_months_stay_in_the_list(home):
    wall_calendar._write("checked.yaml", {"entries": [{"day": "2027-02-10", "title": "Vet", "written": "VET"}]})
    _reading(FAIR)
    wall_calendar.add()
    assert [r["day"] for r in yaml.safe_load((config.WALL_DIR / "checked.yaml").read_text(encoding="utf-8"))["entries"]] == ["2027-02-10", "2027-03-10"]
