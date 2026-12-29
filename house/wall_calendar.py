"""Reads a photo of the calendar on the wall, and adds to the family calendar what a person has checked.

    python -m house.wall_calendar photo.jpg     reads it, and writes what it read to a file. Changes nothing
    python -m house.wall_calendar --add         adds what is new in that file, after you looked at it

The photo and every word on it stay in the house: a local model reads one day at a time. Code decides
which day a box is, from the numbers on the whole board, and what an entry means, from the family's own
rules (config/wall_calendar.local.yaml). What is not clear becomes a question and never a guess.
See docs/WALL_CALENDAR.md.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import yaml

from app.policy import load_policy
from house import board, config, ha
from house.privacy_gateway import NotReachable, ollama_generate
from house.lock import locked

DAY_PROMPT = """This picture shows one box of a wall calendar: one day, with its number in a corner. People
write in it by hand. The number of the day is one number, never a time range like 9-5. Write down everything that is handwritten in it, exactly as it is written. Words that go
on in the next line are one entry. A time range next to the number is an entry by itself. Leave out a big cross
over the whole box, and read what is under it. If a word cannot be read, put a ? in its place. Never add
anything that is not there. Most boxes hold nothing but the number.

Reply with ONLY JSON: {"number": "the number of the day", "entries": ["each entry"]}
If there is nothing but the number: {"number": "the number of the day", "entries": []}"""


class Unclear(RuntimeError):
    """The photo as a whole cannot be used. The message says what a person can do about it."""


# ---- the family's own rules -------------------------------------------------

@dataclass(frozen=True)
class Rules:
    worker: str                                             # whose work a time range is
    initials: dict[str, str] = field(default_factory=dict)  # "L" -> a first name
    after_initial: tuple[str, ...] = ()                     # words that can follow one, like "ortho"
    boxed: str = ""                                         # what a drawn box around a number means
    means: dict[str, str] = field(default_factory=dict)     # an entry -> its title, or "" to ignore it


def load_rules() -> Rules:
    if not config.WALL_RULES_PATH.exists():
        raise Unclear(f"there are no rules for your calendar yet ({config.WALL_RULES_PATH.name}, see docs/WALL_CALENDAR.md)")
    data = yaml.safe_load(config.WALL_RULES_PATH.read_text(encoding="utf-8")) or {}
    kinds = {"worker": str, "initials": dict, "after_initial": list, "boxed": str, "means": dict}
    if not isinstance(data, dict) or (wrong := [k for k, v in data.items() if not isinstance(v, kinds.get(k, ()))]):
        raise ValueError(f"the rules for the wall calendar have the wrong form: {', '.join(map(str, wrong)) if isinstance(data, dict) else ''}")
    return Rules(data.get("worker", ""), {str(k).upper(): str(v) for k, v in data.get("initials", {}).items()},
                 tuple(str(w).lower() for w in data.get("after_initial", [])), data.get("boxed", ""),
                 {_plain(str(k)): str(v or "") for k, v in data.get("means", {}).items()})


def _plain(text: str) -> str:
    text = re.sub(r"(?<=[\dapm])\s*(?:[-–—]|\bto\b)\s*(?=\d)", "-", text, flags=re.IGNORECASE)      # "7 to 11" is "7-11"
    return " ".join(re.sub(r"[^\w@&:/-]+", " ", text).lower().split())


# ---- what an entry means ----------------------------------------------------

@dataclass(frozen=True)
class Entry:
    day: date
    title: str
    on_wall: str                    # the day of its box and the words, as the photo shows them. This is how it is known again
    start: time | None = None       # none: all day
    end: time | None = None         # not after the start: on the next day

    def row(self) -> dict[str, Any]:
        return {"day": self.day.isoformat(), "title": self.title, **({"from": f"{self.start:%H:%M}"} if self.start else {}),
                **({"to": f"{self.end:%H:%M}"} if self.end else {}), "on_wall": self.on_wall}


@dataclass(frozen=True)
class Ask:
    """A question, and what is known already. What has no value is for a person to fill in."""
    question: str
    on_wall: str
    known: dict[str, Any]

    def row(self) -> dict[str, Any]:
        return {"question": self.question, **self.known, "on_wall": self.on_wall}


_CLOCK = r"(\d{1,2})(?:[:.](\d\d))?\s*(?:([ap])\.?(?:m\b\.?)?(?![a-z]))?"
_SPAN = rf"{_CLOCK}(?:\s*(?:-|–|—|\bto\b)\s*{_CLOCK})?"
_RANGE = re.compile(rf"^{_CLOCK}\s*(?:-|–|—|to)\s*{_CLOCK}$", re.IGNORECASE)
_AFTER = re.compile(rf"^(?P<title>.*?)\s*(?P<at>@|\bat\b|\s)\s*{_SPAN}$", re.IGNORECASE)
_BEFORE = re.compile(rf"^{_SPAN}\s+(?P<title>\D.*)$", re.IGNORECASE)


def _minutes(hour: str, minute: str | None, half: str | None) -> tuple[int, bool] | None:
    """(minutes after midnight, whether that is sure). Without AM or PM, 6 to 11 is the morning and 12 to 5 the afternoon."""
    h, m = int(hour), int(minute or 0)
    if h > 23 or m > 59 or half and not 1 <= h <= 12:
        return None
    if half:
        return (h % 12 + (12 if half.lower() == "p" else 0)) * 60 + m, True
    if not 1 <= h <= 12:
        return h * 60 + m, True
    return (h % 12 + (0 if 6 <= h <= 11 else 12)) * 60 + m, not 6 <= h <= 9


def _hours(clock: tuple[str | None, ...]) -> tuple[time, time | None, bool] | None:
    """(from, to, whether it is sure) of "7-11" and the like. The end is the next such hour after the start."""
    if not (begin := _minutes(clock[0] or "", clock[1], clock[2])):
        return None
    (start, sure), end = begin, None
    if clock[0] and clock[0].startswith("0") and not clock[2]:      # "05:00" is the morning
        start, sure = int(clock[0]) * 60 + int(clock[1] or 0), True
    if clock[3]:
        if not (stop := _minutes(clock[3], clock[4], clock[5])):
            return None
        if clock[5] and not clock[2] and int(clock[0] or 0) <= 12:      # "7-11pm" starts in the evening, "9-5pm" does not
            start = min((start, (start + 720) % 1440), key=lambda s: (stop[0] - s) % 1440 or 1440)
            sure = True
        whole_day = clock[5] or any(int(clock[i] or 0) > 12 or (clock[i] or "").startswith("0") for i in (0, 3))     # "18:00-08:00"
        length = (stop[0] - start) % (1440 if whole_day else 720)
        if clock[3].startswith("0") and not clock[5]:       # "20:00-04:00" ends in the morning, but "08:00-05:00" is a day at work
            night = (int(clock[3]) * 60 + int(clock[4] or 0) - start) % 1440
            length = night if 0 < night <= 960 else length
        if not length:
            return None
        end = (start + length) % 1440
    return time(*divmod(start, 60)), None if end is None else time(*divmod(end, 60)), sure


def _on_wall(day: date, text: str) -> str:
    return f"{day.isoformat()} {' '.join(text.split())}".strip()


def understand(day: date, written: str, rules: Rules) -> Entry | Ask | None:
    """What one entry in the box of this day means. None: it is to be ignored."""
    text, when, here = " ".join(written.split()), f"{day:%A, %B} {day.day}", _on_wall(day, written)

    def ask(question: str, **known: Any) -> Ask:
        return Ask(f"{when}: {question}", here, {"day": day.isoformat(), "title": None, **known})
    if _plain(text) in rules.means:
        title = rules.means[_plain(text)]
        return Entry(day, title, here) if title else None
    if "?" in text:
        return ask(f"I can only read \"{text}\". What does it say?")
    if m := _RANGE.match(text):
        hours = _hours(m.groups())
        if not hours:
            return ask(f"\"{text}\" is not a time range that I understand. From when to when is it?",
                       **({"title": f"{rules.worker} works"} if rules.worker else {}), **{"from": None, "to": None})
        if not rules.worker:
            return ask(f"whose hours are \"{text}\"?", **_times(*hours[:2]))
        return Entry(day, f"{rules.worker} works", here, *hours[:2])
    title, hours, sure = text, None, True
    if m := _AFTER.match(text) or _BEFORE.match(text):
        clock = m.groups()[2:] if m.re is _AFTER else m.groups()[:6]
        marked = m.re is _AFTER and m["at"].strip() or any(clock[i] for i in (1, 2, 4, 5))
        hours, title = _hours(clock), m["title"].strip(" ,.-@")
        if not hours or not title:
            return ask(f"what is \"{text}\", and when?", **{"from": None, "to": None})
        sure = bool(marked and hours[2])
    words = "|".join(r"\s?".join(map(re.escape, w)) for w in rules.after_initial)       # handwriting has gaps
    if words and (m := re.match(
            rf"^([a-z])[\s.]*({words})\b(.*)$", title, re.IGNORECASE)):
        who = rules.initials.get(m[1].upper())
        if not who:
            return ask(f"whose is \"{text}\"? I don't know the {m[1].upper()} yet.", **(_times(*hours[:2]) if hours else {}))
        title = f"{who}: {next(w for w in rules.after_initial if w.replace(' ', '') == m[2].lower().replace(' ', ''))}{m[3]}"
    elif not re.search(r"[^\W\d_]{2}", title):
        return ask(f"what does \"{text}\" mean?")
    elif title.isupper():
        title = title.capitalize()
    if not sure:
        return ask(f"at what time is \"{text}\"? Without a time in it, take out the line \"from\".", title=title, **{"from": None, "to": None})
    if not hours:
        return Entry(day, title, here)
    start, end = hours[0], hours[1] or time((hours[0].hour + 1) % 24, hours[0].minute)
    return Entry(day, title, here, start, end)


def _times(start: time, end: time | None) -> dict[str, str]:
    return {"from": f"{start:%H:%M}", **({"to": f"{end:%H:%M}"} if end else {})}


# ---- which day is which -----------------------------------------------------

@dataclass(frozen=True)
class Box:
    number: str
    lines: tuple[str, ...]
    boxed: bool = False
    on_the_line: bool = False       # something is written on the line to the box below
    unread: bool = False            # the model gave no answer that can be used


def _numbers(box: Box) -> list[int]:
    """Mostly one. Some calendars put the 23rd and the 30th into one box."""
    found = [int(n) for n in re.findall(r"\d+", box.number)]
    return found if 0 < len(found) <= 2 and all(1 <= n <= 31 for n in found) else []


def first_day(boxes: list[Box], today: date) -> date:
    """The day of the first box, from all the numbers together. One that was read wrongly does not matter,
    because the others still fit only one stretch of days."""
    there = {i: n[0] for i, b in enumerate(boxes) if (n := _numbers(b))}
    fits: list[tuple[float, date]] = []
    for off in range(-180, 181):        # so that the right month is always among them, however early the photo is
        start = today + timedelta(days=off)
        if start.weekday() in (6, 0):           # weeks on the wall start on Sunday or Monday
            right = sum(n == (start + timedelta(days=i)).day for i, n in there.items())
            fits.append((right / max(len(there), 1), start))
    best = max(fits)[0]
    if len(there) < 20 or best < 0.7:
        raise Unclear("I could not read enough of the day numbers. A photo from straight in front, with no glare, would help")

    def away(start: date) -> int:
        return max((start - today).days, (today - start).days - len(boxes) + 1, 0)
    # April and July can look alike. The one on the wall now is meant, but not if both are near.
    alike = sorted((away(start), start, share) for share, start in fits if share > best - 0.08)
    if len(alike) > 1 and (alike[1][0] - alike[0][0] < 30 or alike[0][2] < best):
        raise Unclear("the day numbers fit more than one month, so I can't tell which one it is")
    return alike[0][1]


def main_month(first: date, count: int) -> date:
    return (first + timedelta(days=count // 2)).replace(day=1)


FRAME = "a box around the number"


def interpret(boxes: list[Box], today: date, rules: Rules) -> tuple[date, list[Entry | Ask], list[str]]:
    """(day of the first box, everything on the board, notes about the photo as a whole)."""
    start, found, notes = first_day(boxes, today), [], []
    days = [start + timedelta(days=i) for i in range(len(boxes))]
    shown = set(days)
    for day, box in zip(days, boxes, strict=True):
        name, numbers = f"{day:%A, %B} {day.day}", _numbers(box)
        if box.unread:
            found.append(Ask(f"{name}: I could not read this day. What stands there?", _on_wall(day, ""), {"day": day.isoformat(), "title": None}))
            continue
        second = day + timedelta(days=board.COLUMNS)
        two = len(numbers) == 2 and numbers == [day.day, second.day]
        if two:
            shown.add(second)
        if box.boxed and two:
            found.append(Ask(f"There is a drawn box around {day:%B} {day.day} or {second:%B} {second.day}. Which day is it?",
                             _on_wall(day, FRAME), {"title": rules.boxed or None, "day": None}))
        elif box.boxed:
            found.append(Entry(day, rules.boxed, _on_wall(day, FRAME)) if rules.boxed else
                         Ask(f"{name}: what does the box around the number mean?", _on_wall(day, FRAME), {"day": day.isoformat(), "title": None}))
        unused = not numbers and day.month != main_month(start, len(boxes)).month
        lines = list({_plain(x): x for x in box.lines}.values())
        words = [x for x in lines if not _RANGE.match(x)]
        for line in lines:
            got = understand(day, line, rules)
            between = ""
            if got and two:
                between = f"stands in the box of both {day:%B} {day.day} and {second:%B} {second.day}"
            elif got and box.on_the_line and second <= days[-1] and words and line == words[-1]:       # the lowest one
                between = f"stands on the line between {day:%B} {day.day} and {second:%B} {second.day}"
            elif got and unused:
                between = f"stands in a box without a number, which could be {day:%B} {day.day}"
            if got and between:
                known = got.row() if isinstance(got, Entry) else {"title": None, **got.known}
                got = Ask(f"\"{line}\" {between}. Which day is it?", _on_wall(day, line),
                          {**{k: known[k] for k in ("title", "from", "to") if k in known}, "day": None})
            if got:
                found.append(got)
    month = main_month(start, len(boxes))
    missing = [d for i in range(31) if (d := month + timedelta(days=i)).month == month.month and d not in shown]
    if missing:
        notes.append(f"{missing[0]:%B} {missing[0].day} to {missing[-1]:%B} {missing[-1].day} is not in the photo. Is the whole table in it?")
    if not start <= today <= days[-1]:
        notes.append(f"I take this for {month:%B %Y}, which is not now. Is that right?")
    return start, found, notes


# ---- looking at the photo ---------------------------------------------------

def _json(raw: str) -> dict[str, Any]:
    text = re.sub(r"^```(?:json)?|```$", "", (raw or "").strip(), flags=re.MULTILINE).strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _ask(prompt: str, picture: bytes, use: Callable[[dict[str, Any]], Any]) -> Any:
    """Two tries. An answer of the wrong form is no answer: None."""
    for _ in range(2):
        try:
            return use(_json(ollama_generate(prompt, 300, picture, config.WALL_MODEL, timeout=600)))
        except NotReachable:
            raise
        except (ValueError, KeyError, TypeError, RuntimeError) as e:       # the last: it was cut off
            print(f"[wall] no answer that can be used: {type(e).__name__}")
    return None


_ONE = re.compile(r"[1-9]|[12]\d|3[01]")


def _day(answer: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    lines = answer["entries"]
    if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
        raise ValueError("no list of entries")
    number, lines = str(answer.get("number") or "").strip(), [t for x in lines if (t := " ".join(x.split())[:120])]
    if _RANGE.match(number):            # it mixes up the two that stand side by side
        lines.insert(0, number)
        number = next((x for x in lines if _ONE.fullmatch(x)), "")
    out: list[str] = []
    for x in lines:
        if x == number:
            continue
        if out and re.match(r"(?:@|at\b)", x, re.IGNORECASE):        # a time that got a line of its own
            out[-1] += f" {x}"
        else:
            out.append(x)
    return number, tuple(out)


SHARP = 1500        # pixels from the first day of a week to the last


def look(photo: Path, show: Callable[[str], None] = print) -> tuple[list[Box], bool]:
    """All days of the board, and whether the photo is sharp enough to trust it with the thin things."""
    if not photo.is_file():
        raise Unclear(f"there is no file {photo}")
    with tempfile.TemporaryDirectory(prefix="hearthbeat-") as folder:       # ffmpeg reads more into a name like 10:30.jpg
        photo = Path(shutil.copyfile(photo, Path(folder) / f"photo{photo.suffix.lower()}"))
        grey = board.open_grey(photo)
        view, rows = board.find(grey)
        (left, _), (right, _) = board.see(view, 0, 0), board.see(view, 1, 0)
        sharp = abs(right - left) / grey.width * board.width_of(photo, grey) >= SHARP
        ink = board.colors(photo, view, grey, rows)
        pictures = board.cut(photo, view, grey, rows)
    marks = [board.marks(ink.box(*divmod(i, board.COLUMNS))) for i in range(len(pictures))]
    boxes: list[Box] = []
    for picture, mark, boxed in zip(pictures, marks, board.drawn([m.frame for m in marks]), strict=True):
        answer = _ask(DAY_PROMPT, picture, _day)
        number, lines = answer or ("", ())
        boxes.append(Box(number, lines, boxed, mark.on_the_line, unread=answer is None))
        if sum(b.unread for b in boxes) > 5:
            raise Unclear("the model at home gives no answers that I can use")
        if len(boxes) % board.COLUMNS == 0:
            show(f"[wall] read {len(boxes)} of {len(pictures)} days")
    return boxes, sharp


# ---- what is new ------------------------------------------------------------

def _tz() -> ZoneInfo:
    return load_policy(config.REPO_ROOT / "config" / "policy.yaml").tz


def on_the_calendar(first: date, last: date) -> list[tuple[str, str, str | None]]:
    """(day, title, start) of what the family calendar holds already. Raises if it cannot be read:
    then nothing is added, rather than twice."""
    tz = _tz()
    known = {s.get("entity_id") for s in ha.get_states()}
    if config.WALL_CALENDAR_ENTITY not in known:
        raise RuntimeError("Home Assistant does not have the family calendar")
    out = []
    for ev in ha.get_calendar_events(config.WALL_CALENDAR_ENTITY, datetime.combine(first, time(), tz).isoformat(),
                                     datetime.combine(last + timedelta(days=1), time(), tz).isoformat()):
        start = ev.get("start") or {}
        if at := start.get("dateTime"):
            here = datetime.fromisoformat(at).astimezone(tz)
            out.append((here.date().isoformat(), _plain(str(ev.get("summary", ""))), f"{here:%H:%M}"))
        else:
            out.append((str(start.get("date")), _plain(str(ev.get("summary", ""))), None))
    return out


def _same(one: str, other: str) -> bool:
    """The same thing on the wall, also if the model read a letter differently this time. Never with other numbers,
    and never with a word more or less: "no school" is not "school"."""
    if one[:10] != other[:10]:
        return False
    a, b = _plain(one[10:]).split(), _plain(other[10:]).split()
    if "".join(a) == "".join(b):
        return True
    return len(a) == len(b) and all(x == y or min(len(x), len(y)) >= 4 and re.findall(r"\d+", x) == re.findall(r"\d+", y)
                                    and difflib.SequenceMatcher(None, x, y).ratio() >= 0.75 for x, y in zip(a, b, strict=True))


def compare(found: list[Entry | Ask], checked: list[dict[str, Any]], month: date) -> dict[str, list]:
    """Against what a person checked earlier. What was answered or left out then is not brought up again."""
    out: dict[str, list] = {"new": [], "ask": [], "gone": [], "known": []}
    seen = []
    for thing in found:
        old = next((r for exact in (True, False) for r in checked if r.get("on_wall") and r not in seen
                    and (r["on_wall"] == thing.on_wall if exact else _same(r["on_wall"], thing.on_wall))), None)
        if old:
            seen.append(old)
            if not old.get("skip"):
                out["known"].append(old)
        else:
            out["new" if isinstance(thing, Entry) else "ask"].append(thing.row())
    # Only against the same board: the one for next month also has some of these days, but not what is written there.
    out["gone"] = [r for r in checked if r.get("on_wall") and not r.get("skip") and f"{month:%Y-%m}" in r.get("boards", ()) and r not in seen]
    return out


def _write(name: str, data: Any, note: str = "") -> Path:
    config.WALL_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = config.WALL_DIR / name
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(note)
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, width=120)
    os.replace(tmp, path)
    return path


def _load(name: str) -> dict[str, Any]:
    try:
        return yaml.safe_load((config.WALL_DIR / name).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}


def _keep_unfinished() -> None:
    """A person may have worked on the last reading, and not added it yet."""
    path, reading = config.WALL_DIR / "reading.yaml", _load("reading.yaml")
    if reading and (reading.get("new") or reading != _load("as_read.yaml")):
        kept = path.with_name(f"reading-{datetime.now():%Y%m%d-%H%M%S}.yaml")
        os.replace(path, kept)
        print(f"[wall] the last reading was not added yet. It is kept as {kept.name}")


HOW_TO = """# Look at everything under "new" and correct it. Take out what is wrong: it does not come back.
# Under "ask", fill in what is empty. What you leave empty is asked again, and what you take out is not.
# Take out of "gone" what is still on the wall. Then: python -m house.wall_calendar --add
"""


def read(photo: Path, today: date | None = None) -> dict[str, Any]:
    """Writes the reading for a person to check. Nothing is added here."""
    rules = load_rules()
    boxes, sharp = look(photo)
    first, found, notes = interpret(boxes, today or datetime.now(_tz()).date(), rules)
    if not sharp:
        notes.append("The photo is small. Is every box around a number in the list? A closer photo shows them better.")
    last, month = first + timedelta(days=len(boxes) - 1), main_month(first, len(boxes))
    _keep_unfinished()
    checked = _load("checked.yaml").get("entries") or []
    changes = compare(found, checked, month)
    for r in changes["known"]:          # the last days of a month stand on two boards
        if f"{month:%Y-%m}" not in r["boards"]:
            r["boards"].append(f"{month:%Y-%m}")
    if changes["known"] and not config.SAVE_ONLY:
        _write("checked.yaml", {"entries": checked})
    reading = {"board": f"{month:%Y-%m}", "first": first.isoformat(), "last": last.isoformat(), "notes": notes,
               **changes}
    _write("as_read.yaml", reading)         # to know later what was changed by hand
    path = _write("reading.yaml", reading, HOW_TO)
    print(f"[wall] {first:%B} {first.day} to {last:%B} {last.day}: " + ", ".join(
        f"{len(reading[k])} {name}" for k, name in (("new", "new"), ("ask", "questions"), ("gone", "gone"), ("known", "known already"))))
    for note in notes:
        print(f"[wall] {note}")
    print(f"[wall] look at {path} and correct it there. Nothing was added yet")
    return reading


def _by_hand(row: Any) -> dict[str, Any] | None:
    """An entry that a person may have written. None: a question that is still open. YAML takes 14:00 for a number."""
    try:
        if "question" in row and any(k in row and row[k] in (None, "") for k in ("day", "title", "from")):
            return None
        out = {"day": date.fromisoformat(str(row["day"])).isoformat(), "title": " ".join(str(row["title"] or "").split())}
        if not out["title"]:
            raise ValueError("no title")
        for k in ("from", "to"):
            if (at := row.get(k)) is not None:
                if isinstance(at, int) and not 60 <= at < 1440:
                    raise ValueError("not a time")
                out[k] = f"{time.fromisoformat(f'{at // 60:02}:{at % 60:02}' if isinstance(at, int) else str(at)):%H:%M}"
        if "to" in out and out["to"] == out.get("from", out["to"]):
            raise ValueError("no start, or an end that is the start")
        return {**out, **({"on_wall": str(row["on_wall"])} if row.get("on_wall") else {})}
    except (KeyError, ValueError, TypeError, AttributeError) as e:
        raise Unclear(f"an entry in reading.yaml has the wrong form: {row}. Nothing was added") from e


def add() -> tuple[int, int, list[dict[str, Any]]]:
    """(added, already there, gone). Only what the checked file says is new, and only once."""
    with locked(config.WALL_DIR / ".lock"):         # two at a time would both add it
        return _add()


def _add() -> tuple[int, int, list[dict[str, Any]]]:
    try:
        reading, as_read = _load("reading.yaml"), _load("as_read.yaml")
    except yaml.YAMLError as e:
        raise Unclear(f"reading.yaml can't be read any more, look at {str(getattr(e, 'problem_mark', '')).strip()}. "
                      "A title with a colon needs quotes. Nothing was added") from e
    if not reading:
        raise Unclear("there is no reading to add")
    rows = {k: [(r, _by_hand(r)) for r in reading.get(k) or []] for k in ("new", "ask")}       # all of it, before the first is added
    ready = [new for k in rows for _, new in rows[k] if new]
    still_open = [r for r, new in rows["ask"] if not new]
    left = {r.get("on_wall") for k in ("new", "ask") for r in reading.get(k) or []}
    out = [{"on_wall": r["on_wall"], "skip": True} for k in ("new", "ask") for r in as_read.get(k) or [] if r["on_wall"] not in left]
    gone = [r for r in reading.get("gone") or [] if isinstance(r, dict)]
    done = [r for r in _load("checked.yaml").get("entries") or [] if r.get("on_wall") not in {g.get("on_wall") for g in gone}] + out

    def remember() -> None:
        if not config.SAVE_ONLY:
            _write("checked.yaml", {"entries": done})
    added = already = 0
    if ready:
        days = [date.fromisoformat(r["day"]) for r in ready]
        there, tz = on_the_calendar(min(days), max(days)), _tz()
    for r in ready:
        day, start = date.fromisoformat(r["day"]), r.get("from")
        if any(r.get("on_wall") and r["on_wall"] == d.get("on_wall") for d in done):
            continue                        # added before a break
        if (r["day"], _plain(r["title"]), start) in there:
            already += 1
        else:
            if start:
                begin = datetime.combine(day, time.fromisoformat(start), tz)
                end = datetime.combine(day, time.fromisoformat(r["to"]), tz) if r.get("to") else begin + timedelta(hours=1)
                if end <= begin:
                    end = datetime.combine(day + timedelta(days=1), end.time(), tz)
                when = {"start_date_time": begin.isoformat(), "end_date_time": end.isoformat()}
            else:
                when = {"start_date": day.isoformat(), "end_date": (day + timedelta(days=1)).isoformat()}
            ha.call_service("calendar", "create_event", {
                "entity_id": config.WALL_CALENDAR_ENTITY, "summary": r["title"], "description": "From the calendar on the wall", **when})
            added += 1
            there.append((r["day"], _plain(r["title"]), start))
        done.append({**r, "boards": [reading.get("board")]})
        remember()                          # after each one, so that a break in the middle adds nothing twice
    remember()
    if not config.SAVE_ONLY:
        rest = {**reading, "new": [], "ask": still_open, "gone": [], "known": [*(reading.get("known") or []), *ready]}
        _write("as_read.yaml", rest)
        _write("reading.yaml", rest, HOW_TO)
    return added, already, gone


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m house.wall_calendar")
    parser.add_argument("photo", nargs="?", type=Path, help="reads this photo and writes down what it read")
    parser.add_argument("--add", action="store_true", help="adds what is new to the family calendar, after you checked it")
    args = parser.parse_args(argv)
    if bool(args.photo) == args.add:
        parser.error("give a photo, or --add")
    try:
        if args.photo:
            read(args.photo)
            return
        added, already, gone = add()
        print(f"[wall] added {added}, {already} were there already")
        for r in gone:
            print(f"[wall] no longer on the wall, please delete it yourself: {r['day']} {r['title']}")
    except httpx.HTTPError as e:
        sys.exit(f"[wall] the model at home or Home Assistant did not answer ({type(e).__name__}). What was added is remembered, so try again")
    except (RuntimeError, ValueError, OSError, yaml.YAMLError) as e:
        sys.exit(f"[wall] {e}")


if __name__ == "__main__":
    main()
