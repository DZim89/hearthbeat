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
from house.wall_calendar import Ask, Box, Entry, Unclear, first_day, interpret, understand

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
# Gemma 4 8B read all of it right, but on these days it gave the hours as the number and the other way round.
SWAPPED = {date(2027, 2, 28), date(2027, 3, 4), date(2027, 3, 9), date(2027, 3, 18), date(2027, 3, 23), date(2027, 4, 1)}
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
        entries = WRITTEN.get(day, [])
        if day in SWAPPED:
            number, entries = entries[0], [number]
        elif entries == ["S.DENTIST @ 4"]:
            entries = ["S.DENT IST", "@ 4"]
        return "```json\n" + json.dumps({"number": number, "entries": entries}) + "\n```"
    monkeypatch.setattr(wall_calendar, "ollama_generate", answer)
    return asked


@needs_ffmpeg
def test_the_made_up_calendar_is_read(rules, model, capsys):
    reading = wall_calendar.read(PHOTO, TODAY)
    assert (reading["first"], reading["last"]) == ("2027-02-28", "2027-04-03") and len(model) == 35
    assert [(r["day"], r["title"], r.get("from"), r.get("to")) for r in reading["new"]] == [
        ("2027-02-28", "Casey works", "11:00", "19:00"), ("2027-03-02", "Casey works", "07:00", "11:00"),
        ("2027-03-04", "Casey works", "12:00", "19:00"), ("2027-03-05", "Payday", None, None), ("2027-03-09", "Casey works", "07:00", "11:00"),
        ("2027-03-10", "Book fair", None, None), ("2027-03-13", "Casey works", "11:00", "22:00"), ("2027-03-15", "No school", None, None),
        ("2027-03-18", "Casey works", "12:00", "19:00"), ("2027-03-19", "Payday", None, None), ("2027-03-23", "Casey works", "07:00", "11:00"),
        ("2027-03-25", "Sam: dentist", "16:00", "17:00"), ("2027-04-01", "Casey works", "14:00", "22:00")]
    line, unknown = reading["ask"]
    assert line == {"question": "\"R.ORTHO @ 2\" stands on the line between March 17 and March 24. Which day is it?", "title": "Riley: ortho",
                    "from": "14:00", "to": "15:00", "day": None, "on_wall": "2027-03-17 R.ORTHO @ 2"}
    assert unknown["question"].startswith("Tuesday, March 30: whose is \"Q.ORTHO @ 10\"?") and unknown["title"] is None
    out = capsys.readouterr().out
    assert "13 new, 2 questions, 0 gone, 0 known already" in out and not re.search("Casey|Sam|dentist|ORTHO", out)


@needs_ffmpeg
def test_every_day_is_cut_out_and_no_picture_stays(rules, model, monkeypatch, tmp_path):
    monkeypatch.setattr(board.tempfile, "tempdir", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    wall_calendar.read(PHOTO, TODAY)
    assert all(p.startswith(b"\x89PNG") for p in model) and len(set(model)) == 35
    assert list((tmp_path / "t").iterdir()) == []
    assert sorted(p.name for p in (tmp_path / "wall").iterdir()) == ["as_read.yaml", "reading.yaml"]


@pytest.mark.parametrize("answer", ["", "I see a calendar.", "[]", '{"number": "3"}', '{"number": "3", "entries": "7-11"}', '{"number": "3", "entries": [7]}'])
def test_an_answer_of_the_wrong_form_is_asked_for_once_more(monkeypatch, answer):
    monkeypatch.setattr(wall_calendar, "ollama_generate", call := MagicMock(side_effect=[answer, '{"number": "3", "entries": []}']))
    assert wall_calendar._ask(wall_calendar.DAY_PROMPT, b"x", wall_calendar._day) == ("3", ())
    call.side_effect = [answer, RuntimeError("the local model's answer was cut off")]
    assert wall_calendar._ask(wall_calendar.DAY_PROMPT, b"x", wall_calendar._day) is None


@needs_ffmpeg
def test_a_day_that_was_not_read_is_a_question_and_a_silent_model_ends_it(rules, model, monkeypatch):
    good, bad = wall_calendar.ollama_generate, {12}

    def answer(*args, **kw):
        if len(model) in bad:
            raise RuntimeError("cut off")
        return good(*args, **kw)
    monkeypatch.setattr(wall_calendar, "ollama_generate", answer)
    model_day = wall_calendar._ask

    def ask(*args):
        got = model_day(*args)
        if got is None:
            model.append(b"")
        return got
    monkeypatch.setattr(wall_calendar, "_ask", ask)
    assert wall_calendar.read(PHOTO, TODAY)["ask"][0]["question"] == "Friday, March 12: I could not read this day. What stands there?"
    monkeypatch.setattr(wall_calendar, "ollama_generate", MagicMock(side_effect=RuntimeError("cut off")))
    with pytest.raises(Unclear, match="no answers that I can use"):
        wall_calendar.read(PHOTO, TODAY)
    monkeypatch.setattr(wall_calendar, "ollama_generate", MagicMock(side_effect=privacy_gateway.NotReachable("not in this house")))
    with pytest.raises(privacy_gateway.NotReachable):
        wall_calendar.read(PHOTO, TODAY)


@pytest.mark.parametrize("answer, number, lines", [       # all but the last as the model really gave them
    ({"number": "11-7", "entries": ["28"]}, "28", ("11-7",)), ({"number": "2-10", "entries": [""]}, "", ("2-10",)),
    ({"number": "25", "entries": ["S.DENT IST", "@ 4"]}, "25", ("S.DENT IST @ 4",)), ({"number": "7", "entries": ["7", "7-11"]}, "7", ("7-11",)),
    ({"number": "23/30", "entries": []}, "23/30", ()),
])
def test_what_the_model_mixes_up_is_put_right(answer, number, lines):
    assert wall_calendar._day(answer) == (number, lines)


@needs_ffmpeg
def test_any_file_name_will_do(rules, model, tmp_path):
    shutil.copyfile(PHOTO, tmp_path / "IMG%03d.jpg")
    assert len(wall_calendar.look(tmp_path / "IMG%03d.jpg")[0]) == 35
    with pytest.raises(Unclear, match="no file"):
        wall_calendar.look(tmp_path / "none.jpg")


def test_two_at_a_time_wait_for_each_other(home, monkeypatch):
    held = []
    monkeypatch.setattr(wall_calendar, "locked", MagicMock(side_effect=lambda path: held.append(path) or MagicMock()))
    monkeypatch.setattr(wall_calendar, "_add", lambda: (len(held), 0, []))
    assert wall_calendar.add() == (1, 0, []) and held[0].parent == config.WALL_DIR


def test_the_photo_goes_to_the_house_only(monkeypatch):
    monkeypatch.setattr(httpx, "post", post := MagicMock())
    monkeypatch.setattr(config, "MODEL_MAY_BE_OUTSIDE", False)
    monkeypatch.setattr(config, "OLLAMA_BASE", "http://8.8.8.8:11434")
    for allowed in (False, True):           # also if text may go outside
        monkeypatch.setattr(config, "MODEL_MAY_BE_OUTSIDE", allowed)
        with pytest.raises(privacy_gateway.NotReachable):
            privacy_gateway.ollama_generate("x", picture=b"photo", model="gemma4")
    assert not post.called
    monkeypatch.setattr(config, "OLLAMA_BASE", "http://127.0.0.1:11434")
    post.return_value.json.return_value = {"response": "ok"}
    assert privacy_gateway.ollama_generate("x", picture=b"photo", model="gemma4", timeout=600) == "ok"
    assert [c.kwargs["url"].rsplit("/", 1)[1] for c in post.call_args_list] == ["show", "generate"]       # where the model runs, then the photo
    sent = post.call_args.kwargs
    assert sent["json"]["images"] == ["cGhvdG8="] and sent["json"]["model"] == "gemma4" and sent["timeout"] == 600
    privacy_gateway.ollama_generate("x")
    assert "images" not in post.call_args.kwargs["json"] and post.call_args.kwargs["json"]["model"] == config.GEMMA_MODEL


@pytest.mark.parametrize("name, says", [("gemma4:cloud", {}), ("gemma4:31b-cloud", {}), ("Gemma4:Cloud", {}), ("mine", {"remote_host": "https://x"})])
def test_a_model_that_runs_in_a_cloud_gets_nothing(monkeypatch, name, says):
    """Ollama passes these on by itself, so the address of the server in the house says nothing."""
    monkeypatch.setattr(httpx, "post", post := MagicMock())
    post.return_value.json.return_value = {"response": "ok", **says}
    monkeypatch.setattr(config, "OLLAMA_BASE", "http://127.0.0.1:11434")
    monkeypatch.setattr(config, "GEMMA_MODEL", name)
    for allowed, more in ((False, {"picture": b"photo", "model": name}), (True, {"picture": b"photo", "model": name}), (False, {})):
        monkeypatch.setattr(config, "MODEL_MAY_BE_OUTSIDE", allowed)
        with pytest.raises(privacy_gateway.NotReachable, match="runs in a cloud"):
            privacy_gateway.ollama_generate("x", **more)
    assert all(c.kwargs["url"].endswith("/api/show") for c in post.call_args_list)
    assert (config.OLLAMA_BASE, name) not in privacy_gateway._runs_here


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


def test_a_board_hung_up_early_is_not_taken_for_another_month(rules):
    for year, month in ((y, m) for y in (2027, 2028) for m in range(1, 13)):
        begin = date(year, month, 1)
        for start in (begin - timedelta(days=(begin.weekday() + 1) % 7), begin - timedelta(days=begin.weekday())):      # weeks from Sunday, and from Monday
            for ahead in (-20, 0, 10, 24, 30):
                try:
                    assert first_day(_boxes(start), begin - timedelta(days=ahead)) == start
                except Unclear:             # some months do look alike, and then it says so. But not while one is on the wall
                    assert ahead > 0
    assert interpret(_boxes(START), date(2027, 2, 20), rules)[2] == ["I take this for March 2027, which is not now. Is that right?"]


def test_a_week_that_is_not_in_the_photo_is_said(rules):
    april = date(2027, 3, 28), date(2027, 4, 5)
    assert interpret(_boxes(april[0], 28), april[1], rules)[2] == ["April 25 to April 30 is not in the photo. Is the whole table in it?"]
    assert interpret(_boxes(april[0] + timedelta(days=7), 28), april[1], rules)[2] == ["April 1 to April 3 is not in the photo. Is the whole table in it?"]


def test_two_days_in_one_box(rules):
    may = _boxes(date(2027, 4, 25), 35)
    may[28] = Box("23/30", ("DENTIST @ 2", "7-11"))
    may[29] = Box("24/31", (), boxed=True)
    _, found, notes = interpret(may, date(2027, 5, 3), rules)
    assert [f.question for f in found] == [f"\"{x}\" stands in the box of both May 23 and May 30. Which day is it?" for x in ("DENTIST @ 2", "7-11")] + [
        "There is a drawn box around May 24 or May 31. Which day is it?"] and notes == []


def test_a_note_in_an_unused_box(rules):
    boxes = _boxes(START)
    boxes[0], boxes[3] = Box("", ("MILK",)), Box("", ("7-11",))
    unused, work = interpret(boxes, TODAY, rules)[1]
    assert "a box without a number" in unused.question and work.title == "Casey works"      # in the month itself the number was only not read


# ---- what an entry means ----------------------------------------------------

DAY = date(2027, 3, 10)


@pytest.mark.parametrize("written, start, end", [
    ("7-11", (7, 0), (11, 0)), ("12-7", (12, 0), (19, 0)), ("11-10", (11, 0), (22, 0)), ("2-10", (14, 0), (22, 0)), ("1 - 9", (13, 0), (21, 0)),
    ("9:30-5", (9, 30), (17, 0)), ("7a-3p", (7, 0), (15, 0)), ("6pm-11pm", (18, 0), (23, 0)), ("10–6", (10, 0), (18, 0)), ("8 to 4", (8, 0), (16, 0)),
    ("10p-6a", (22, 0), (6, 0)), ("5-12", (17, 0), (0, 0)), ("7-11pm", (19, 0), (23, 0)), ("9-5pm", (9, 0), (17, 0)), ("11pm-7", (23, 0), (7, 0)),
    ("18:00-08:00", (18, 0), (8, 0)), ("20:00-10:00", (20, 0), (10, 0)), ("08:00-17:00", (8, 0), (17, 0)), ("22-6", (22, 0), (6, 0)), ("05:00-09:00", (5, 0), (9, 0)), ("08:00-05:00", (8, 0), (17, 0)),
    ("20:00-04:00", (20, 0), (4, 0)), ("22:00-05:30", (22, 0), (5, 30)), ("8-05", (8, 0), (17, 0)),
])
def test_a_time_range_is_always_work(rules, written, start, end):
    assert understand(DAY, written, rules) == Entry(DAY, "Casey works", f"2027-03-10 {written}", time(*start), time(*end))


@pytest.mark.parametrize("written, title, start, end", [
    ("R.ORTHO @ 2", "Riley: ortho", (14, 0), (15, 0)), ("R ORTHO@2", "Riley: ortho", (14, 0), (15, 0)), ("RORTHO @ 2", "Riley: ortho", (14, 0), (15, 0)),
    ("s. dentist", "Sam: dentist", None, None), ("S.DENT IST @ 4", "Sam: dentist", (16, 0), (17, 0)),
    ("NO SCHOOL", "No school", None, None), ("Ski trip for Riley", "Ski trip for Riley", None, None), ("Party at 5", "Party", (17, 0), (18, 0)),
    ("Soccer 7-11 store", "Soccer 7-11 store", None, None), ("DENTIST 3:30", "Dentist", (15, 30), (16, 30)), ("DENTIST 3PM", "Dentist", (15, 0), (16, 0)),
    ("3:30 dentist", "dentist", (15, 30), (16, 30)), ("SOCCER @ 5:30-7", "Soccer", (17, 30), (19, 0)), ("DINNER @ 7 pm", "Dinner", (19, 0), (20, 0)),
    ("BREAKFAST @ 8am", "Breakfast", (8, 0), (9, 0)), ("PARTY @ 11p", "Party", (23, 0), (0, 0)), ("MEET AT PARK", "Meet at park", None, None),
])
def test_everything_else_is_something_to_do(rules, written, title, start, end):
    got = understand(DAY, written, rules)
    assert isinstance(got, Entry) and (got.title, got.start, got.end) == (title, time(*start) if start else None, time(*end) if end else None)


@pytest.mark.parametrize("written, asks, known", [
    ("Q.ORTHO @ 10", "I don't know the Q yet", {"title": None, "from": "10:00"}), ("BOOK FA?R", "What does it say?", {"title": None}),
    ("X", "what does \"X\" mean?", {"title": None}), ("10", "what does \"10\" mean?", {"title": None}),
    ("25-3", "not a time range", {"title": "Casey works", "from": None}), ("@ 4", "and when?", {"title": None, "from": None}), ("5-5:75", "not a time range", {"from": None}),
    ("DINNER @ 7", "at what time", {"title": "Dinner", "from": None}), ("CONCERT @ 6:30", "at what time", {"title": "Concert", "from": None}),
    ("PRACTICE 5-6", "at what time", {"title": "Practice", "from": None}), ("GRADE 3", "at what time", {"title": "Grade", "from": None}),
])
def test_what_is_not_clear_is_a_question(rules, written, asks, known):
    got = understand(DAY, written, rules)
    assert isinstance(got, Ask) and got.question.startswith("Wednesday, March 10: ") and asks in got.question
    assert {k: got.row()[k] for k in known} == known and got.row()["day"] == "2027-03-10"


def test_the_rules_answer_for_every_day(rules):
    assert understand(DAY, "XX", rules) is None
    known = wall_calendar.Rules("Casey", means={wall_calendar._plain("H.B.!"): "Half birthday"})
    assert understand(DAY, "H.B.!", known) == Entry(DAY, "Half birthday", "2027-03-10 H.B.!")
    assert "whose hours" in understand(DAY, "7-11", wall_calendar.Rules("")).question


def test_a_box_without_a_meaning_is_a_question():
    boxes = _boxes(START)
    boxes[5] = Box("5", (), boxed=True)
    _, [ask], _ = interpret(boxes, TODAY, wall_calendar.Rules("Casey"))
    assert ask.question == "Friday, March 5: what does the box around the number mean?"


def test_only_the_lowest_entry_is_on_the_line(rules):
    boxes = _boxes(START)
    boxes[17] = Box("17", ("7-11", "BOOK FAIR", "R.ORTHO @ 2"), boxed=True, on_the_line=True)
    boxes[18] = Box("18", ("7-11",), on_the_line=True)          # nothing that could belong to the box below
    *sure, ask, last = interpret(boxes, TODAY, rules)[1]
    assert [(e.day.day, e.title) for e in [*sure, last]] == [(17, "Payday"), (17, "Casey works"), (17, "Book fair"), (18, "Casey works")]
    assert ask.on_wall == "2027-03-17 R.ORTHO @ 2" and "on the line between March 17 and March 24" in ask.question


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
        kind, more = ("dateTime", "_time") if "start_date_time" in data else ("date", "")
        assert data[f"end_date{more}"] > data[f"start_date{more}"]
        calendar.append({"summary": data["summary"], **{k: {kind: data[f"{k}_date{more}"]} for k in ("start", "end")}})
    monkeypatch.setattr(ha, "get_states", lambda: [{"entity_id": e} for e in there])
    monkeypatch.setattr(ha, "get_calendar_events", lambda entity, start, end: list(calendar))
    monkeypatch.setattr(ha, "call_service", call)
    return calendar, there


MARCH = {date(2027, 3, 9): ["7-11"], date(2027, 3, 10): ["BOOK FAIR"]}


@pytest.fixture()
def photo(home, monkeypatch):
    """Reads a board with these entries, as if it had been photographed."""
    def take(shows, start=START, today=TODAY, hand=None):
        boxes = [Box(str(d.day), tuple(shows.get(d, ()))) for d in (start + timedelta(days=i) for i in range(35))]
        monkeypatch.setattr(wall_calendar, "look", lambda photo: (boxes, True))
        reading = wall_calendar.read(Path("photo.jpg"), today)
        if hand:
            by_hand(hand)
        return reading
    return take


def by_hand(change):
    """A person works on the file, as text."""
    path = config.WALL_DIR / "reading.yaml"
    text = path.read_text(encoding="utf-8")
    assert (new := change(text)) != text
    path.write_text(new, encoding="utf-8")


def _counts(reading):
    return tuple(len(reading[k]) for k in ("new", "ask", "gone", "known"))


def test_what_was_checked_is_added_once(home, photo):
    calendar, _ = home
    assert _counts(photo(MARCH)) == (2, 0, 0, 0)
    assert wall_calendar.add() == (2, 0, [])
    assert calendar == [{"summary": "Casey works", "start": {"dateTime": "2027-03-09T07:00:00-08:00"}, "end": {"dateTime": "2027-03-09T11:00:00-08:00"}},
                        {"summary": "Book fair", "start": {"date": "2027-03-10"}, "end": {"date": "2027-03-11"}}]
    assert wall_calendar.add() == (0, 0, [])
    assert _counts(photo({**MARCH, date(2027, 3, 10): ["BOOK FAlR"]})) == (0, 0, 0, 2)       # the same board again, with a letter read differently
    assert wall_calendar.add() == (0, 0, []) and len(calendar) == 2
    assert not list(config.WALL_DIR.glob("reading-*"))


def test_what_stands_on_the_calendar_already_is_not_added(home, photo):
    calendar, _ = home
    calendar += [{"summary": "casey  works", "start": {"dateTime": "2027-03-09T15:00:00+00:00"}},      # 7 AM at home
                 {"summary": "Book fair", "start": {"dateTime": "2027-03-10T09:00:00-08:00"}}]          # another entry: it has a time
    photo(MARCH)
    assert wall_calendar.add() == (1, 1, []) and len(calendar) == 3


def test_a_change_on_the_wall_shows_and_only_the_new_part_is_added(home, photo, capsys):
    calendar, _ = home
    photo(MARCH)
    wall_calendar.add()
    reading = photo({**MARCH, date(2027, 3, 9): ["12-7"]})
    assert [r["on_wall"] for r in reading["new"]] == ["2027-03-09 12-7"] and [r["on_wall"] for r in reading["gone"]] == ["2027-03-09 7-11"]
    wall_calendar.main(["--add"])
    assert "no longer on the wall, please delete it yourself: 2027-03-09 Casey works" in capsys.readouterr().out
    assert len(calendar) == 3
    assert _counts(photo({**MARCH, date(2027, 3, 9): ["12-7"]})) == (0, 0, 0, 2)              # said once


@pytest.mark.parametrize("before, after, same", [
    ("SCHOOL", "NO SCHOOL", False), ("BOOK FAIR", "BOOK FAlR", True), ("S.DENTIST @ 4", "S.DENT IST @ 4", True), ("VET @ 3", "VET @ 4", False),
    ("PIANO", "PIANO OFF", False), ("SAM GAME", "RILEY GAME", False), ("SOCCER", "S0CCER", False),
    ("7-11", "7–11", True), ("7-11", "7 to 11", True), ("7-11", "7-10", False),
])
def test_only_a_letter_read_differently_is_the_same(before, after, same):
    assert wall_calendar._same(f"2027-03-10 {before}", f"2027-03-10 {after}") is same


def test_what_the_model_missed_can_be_taken_out_of_gone(home, photo):
    photo(MARCH)
    wall_calendar.add()
    photo({date(2027, 3, 9): ["7-11"]}, hand=lambda t: re.sub(r"gone:\n(- .*\n(  .*\n)+)", "gone: []\n", t))
    assert wall_calendar.add() == (0, 0, [])
    assert _counts(photo(MARCH)) == (0, 0, 0, 2)


def test_the_next_month_does_not_call_this_one_gone(home, photo):
    photo({**MARCH, date(2027, 3, 30): ["S.DENTIST @ 2"], date(2027, 4, 1): ["2-10"]})
    wall_calendar.add()
    april = photo({date(2027, 4, 1): ["2-10"], date(2027, 4, 20): ["VET @ 3"]}, start=date(2027, 3, 28), today=date(2027, 4, 2))
    assert _counts(april) == (1, 0, 0, 1)
    wall_calendar.add()
    erased = photo({date(2027, 4, 20): ["VET @ 3"]}, start=date(2027, 3, 28), today=date(2027, 4, 2))
    assert [r["on_wall"] for r in erased["gone"]] == ["2027-04-01 2-10"]           # it was on this board too, though added from the other
    assert _counts(photo({**MARCH, date(2027, 3, 30): ["S.DENTIST @ 2"], date(2027, 4, 1): ["2-10"]})) == (0, 0, 0, 4)


def test_corrections_by_hand_stay(home, photo):
    calendar, _ = home
    photo(MARCH, hand=lambda t: t.replace("title: Book fair", "title: 'Riley: book fair'\n  from: 9:00").replace("day: '2027-03-10'", "day: 2027-03-11"))
    assert wall_calendar.add() == (2, 0, [])
    assert calendar[1]["summary"] == "Riley: book fair" and calendar[1]["start"]["dateTime"].startswith("2027-03-11T09:00")
    assert _counts(photo(MARCH)) == (0, 0, 0, 2)


def test_what_a_person_takes_out_does_not_come_back(home, photo):
    photo(MARCH, hand=lambda t: re.sub(r"- day: '2027-03-10'\n(  .*\n)+", "", t))
    assert wall_calendar.add() == (1, 0, [])
    assert _counts(photo(MARCH)) == (0, 0, 0, 1)


def test_an_answer_counts_and_an_open_question_stays(home, photo):
    calendar, _ = home
    shows = {date(2027, 3, 10): ["DINNER @ 7"], date(2027, 3, 11): ["BOOK FA?R"], date(2027, 3, 12): ["GRADE 3"], date(2027, 3, 13): ["X"]}
    photo(shows, hand=lambda t: re.sub(r"- question: '?Saturday.*\n(  .*\n)+", "", t.replace("title: Dinner\n  from: null\n  to: null", "title: Dinner\n  from: 19:00\n  to: null")
                                       .replace("title: Grade\n  from: null\n  to: null", "title: Grade 3 trip")))
    assert wall_calendar.add() == (2, 0, [])
    assert [(c["summary"], *c["start"].values()) for c in calendar] == [("Dinner", "2027-03-10T19:00:00-08:00"), ("Grade 3 trip", "2027-03-12")]
    assert [a["on_wall"] for a in wall_calendar._load("reading.yaml")["ask"]] == ["2027-03-11 BOOK FA?R"]
    by_hand(lambda t: t.replace("title: null", "title: Book fair"))                   # later
    assert wall_calendar.add() == (1, 0, [])
    assert _counts(photo(shows)) == (0, 0, 0, 3)


@pytest.mark.parametrize("entry", ["{title: x}", "{day: soon, title: x}", "{day: 2027-03-24, title: x, from: noon}", "just words", "{day: 2027-03-24, title: }",
                                   "{day: 2027-03-24, title: x, from: 14}", "{day: 2027-03-24, title: x, to: 14:00}", "{day: 2027-03-24, title: a: b}"])
def test_a_slip_by_hand_is_said_before_anything_is_added(home, photo, entry):
    photo(MARCH, hand=lambda t: t.replace("\nnew:\n", f"\nnew:\n- {entry}\n"))
    with pytest.raises(Unclear, match="Nothing was added"):
        wall_calendar.add()
    assert home[0] == []


def test_a_night_ends_on_the_next_day(home, photo):
    photo(MARCH, hand=lambda t: t.replace("\nnew:\n", "\nnew:\n- {day: 2027-03-13, title: Casey works, from: 22:00, to: 06:00}\n"))
    wall_calendar.add()
    assert (home[0][0]["start"]["dateTime"], home[0][0]["end"]["dateTime"]) == ("2027-03-13T22:00:00-08:00", "2027-03-14T06:00:00-07:00")     # the clocks change that night


def test_work_that_was_not_added_is_kept(home, photo, capsys):
    photo(MARCH, hand=lambda t: t.replace("Book fair", "Book fair at school"))
    photo(MARCH)
    [kept] = config.WALL_DIR.glob("reading-*.yaml")
    assert "Book fair at school" in kept.read_text(encoding="utf-8") and kept.name in capsys.readouterr().out


def test_a_break_in_the_middle_adds_nothing_twice(home, photo, monkeypatch):
    calendar, _ = home
    call, left = ha.call_service, [1]

    def breaks(*args):
        if not left:
            raise httpx.ConnectError("x")
        left.pop()
        call(*args)
    monkeypatch.setattr(ha, "call_service", breaks)
    photo(MARCH)
    with pytest.raises(SystemExit, match="try again"):
        wall_calendar.main(["--add"])
    monkeypatch.setattr(ha, "call_service", call)
    monkeypatch.setattr(ha, "get_calendar_events", lambda *a: [])   # even if the calendar is slow to show it
    assert wall_calendar.add() == (1, 0, []) and len(calendar) == 2


def test_nothing_is_added_blindly(home, photo, monkeypatch):
    calendar, there = home
    with pytest.raises(Unclear, match="no reading"):
        wall_calendar.add()
    photo(MARCH)
    there.clear()
    with pytest.raises(RuntimeError, match="does not have the family calendar"):
        wall_calendar.add()
    there.add(config.CALENDAR_ENTITY)
    monkeypatch.setattr(ha, "get_calendar_events", MagicMock(side_effect=httpx.ConnectError("x")))
    with pytest.raises(httpx.ConnectError):
        wall_calendar.add()
    assert calendar == [] and not (config.WALL_DIR / "checked.yaml").exists()


def test_save_only_remembers_nothing_as_added(home, photo, monkeypatch):
    monkeypatch.setattr(config, "SAVE_ONLY", True)
    monkeypatch.setattr(ha, "call_service", MagicMock(return_value=[]))
    photo(MARCH)
    wall_calendar.add()
    assert not (config.WALL_DIR / "checked.yaml").exists() and len(wall_calendar._load("reading.yaml")["new"]) == 2


def test_the_entries_can_go_to_another_calendar(home, photo, monkeypatch):
    monkeypatch.setattr(config, "WALL_CALENDAR_ENTITY", "calendar.family")
    home[1].add("calendar.family")
    monkeypatch.setattr(ha, "call_service", call := MagicMock())
    photo(MARCH)
    wall_calendar.add()
    assert {c.args[2]["entity_id"] for c in call.call_args_list} == {"calendar.family"}
