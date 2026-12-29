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
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from app.policy import load_policy
from house import board, config, ha
from house.privacy_gateway import ollama_generate

DAY_PROMPT = """This picture shows one box of a wall calendar: one day, with its number in a corner. People
write in it by hand. Write down everything that is handwritten in it, exactly as it is written. Words that go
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
    return " ".join(re.sub(r"[^\w@&:/-]+", " ", text).lower().split())


# ---- what an entry means ----------------------------------------------------

@dataclass(frozen=True)
class Entry:
    day: date
    title: str
    written: str                    # as it stands on the wall
    start: time | None = None       # none: all day
    end: time | None = None

    def row(self) -> dict[str, Any]:
        return {"day": self.day.isoformat(), "title": self.title, "written": self.written,
                **({"from": f"{self.start:%H:%M}"} if self.start else {}), **({"to": f"{self.end:%H:%M}"} if self.end else {})}


_CLOCK = r"(\d{1,2})(?:[:.](\d\d))?\s*([ap])?\.?m?\.?"
_RANGE = re.compile(rf"^{_CLOCK}\s*(?:-|–|—|to)\s*{_CLOCK}$", re.IGNORECASE)
_AT = re.compile(rf"\s*(?:@|\bat\b)\s*{_CLOCK}$", re.IGNORECASE)


def _clock(hour: str, minute: str | None, half: str | None, after: time | None = None) -> time | None:
    """An hour without AM or PM: 6 to 11 is the morning, 12 to 5 the afternoon. An end is the next such hour after the start."""
    h, m = int(hour), int(minute or 0)
    if not 0 <= h <= 23 or m > 59 or h > 12 and half:
        return None
    if half:
        h = h % 12 + (12 if half.lower() == "p" else 0)
    elif 1 <= h <= 12:
        choices = [time(h % 12, m), time(h % 12 + 12, m)]
        if after is not None:
            return next((t for t in choices if t > after), None)
        h = h % 12 + (0 if 6 <= h <= 11 else 12)
    found = time(h, m)
    return found if after is None or found > after else None


def understand(day: date, written: str, rules: Rules) -> Entry | str:
    """An entry, "" for something to ignore, or a question."""
    text, when = " ".join(written.split()), f"{day:%A, %B} {day.day}"
    if _plain(text) in rules.means:
        title = rules.means[_plain(text)]
        return Entry(day, title, text) if title else ""
    if "?" in text:
        return f"{when}: I can only read \"{text}\". What does it say?"
    if m := _RANGE.match(text):
        start = _clock(m[1], m[2], m[3])
        end = _clock(m[4], m[5], m[6], start) if start else None
        if not start or not end:
            return f"{when}: \"{text}\" is not a time range that I understand. From when to when is it?"
        return Entry(day, f"{rules.worker} works", text, start, end) if rules.worker else (
            f"{when}: whose hours are \"{text}\"?")
    start, title = None, text
    if m := _AT.search(text):
        start, title = _clock(m[1], m[2], m[3]), text[:m.start()].strip(" ,.-")
        if not start or not title:
            return f"{when}: what is \"{text}\", and when?"
    if rules.after_initial and (m := re.match(
            rf"^([a-z])[\s.]*({'|'.join(map(re.escape, rules.after_initial))})\b(.*)$", title, re.IGNORECASE)):
        who = rules.initials.get(m[1].upper())
        if not who:
            return f"{when}: whose is \"{text}\"? I don't know the {m[1].upper()} yet."
        title = f"{who}: {m[2].lower()}{m[3]}"
    elif not re.search(r"[^\W\d_]{2}", title):
        return f"{when}: what does \"{text}\" mean?"
    elif title.isupper():
        title = title.capitalize()
    return Entry(day, title, text, start, time(start.hour + 1, start.minute) if start and start.hour < 23 else None)


# ---- which day is which -----------------------------------------------------

@dataclass(frozen=True)
class Box:
    number: str
    lines: tuple[str, ...]
    boxed: bool = False
    on_the_line: bool = False       # all of it is written on the line to the box below


def first_day(boxes: list[Box], today: date) -> date:
    """The day of the first box, from all the numbers together. One that was read wrongly does not matter,
    because the others still fit only one stretch of days."""
    numbers = [int(b.number) if re.fullmatch(r"[1-9]|[12]\d|3[01]", b.number) else None for b in boxes]
    there = [i for i, n in enumerate(numbers) if n]
    fits: list[tuple[float, date]] = []
    for back in range(-21, 50):         # a photo is taken while the board is in use, or shortly before or after
        start = today - timedelta(days=back)
        if start.weekday() not in (6, 0):           # weeks on the wall start on Sunday or Monday
            continue
        right = sum(numbers[i] == (start + timedelta(days=i)).day for i in there)
        fits.append((right / max(len(there), 1), start))
    fits.sort(reverse=True)
    if len(there) < 20 or fits[0][0] < 0.7:
        raise Unclear("I could not read enough of the day numbers. A photo from straight in front, with no glare, would help")
    if fits[1][0] > fits[0][0] - 0.08:
        raise Unclear("the day numbers fit more than one month, so I can't tell which one it is")
    return fits[0][1]


def interpret(boxes: list[Box], today: date, rules: Rules, checked: list[dict[str, Any]] = ()) -> tuple[date, list[Entry], list[str]]:     # type: ignore[assignment]
    """`checked`: what a person said yes to earlier. The same words on the same day mean the same again, so nothing is asked twice."""
    start, entries, questions = first_day(boxes, today), [], []
    known = {_key(r): Entry(date.fromisoformat(r["day"]), r["title"], r["written"],
                            *(time.fromisoformat(r[k]) if r.get(k) else None for k in ("from", "to"))) for r in checked}
    for i, box in enumerate(boxes):
        day = start + timedelta(days=i)
        if not box.number and not box.lines:
            continue                                # an unused box before the 1st or after the last day
        if box.on_the_line and i + board.COLUMNS < len(boxes):
            below = day + timedelta(days=board.COLUMNS)
            for line in box.lines:
                if old := next((known[k] for d in (day, below) if (k := (d.isoformat(), _plain(line))) in known), None):
                    entries.append(old)
                elif _plain(line) not in rules.means or rules.means[_plain(line)]:
                    questions.append(f"\"{line}\" stands on the line between {day:%B} {day.day} and {below:%B} {below.day}. Which day is it?")
            continue
        if box.boxed:
            if rules.boxed:
                entries.append(Entry(day, rules.boxed, "a box around the number"))
            else:
                questions.append(f"{day:%A, %B} {day.day}: what does the box around the number mean?")
        found = [known.get((day.isoformat(), _plain(line))) or understand(day, line, rules) for line in box.lines]
        entries += [f for f in found if isinstance(f, Entry)]
        questions += [f for f in found if isinstance(f, str) and f]
    return start, entries, questions


# ---- looking at the photo ---------------------------------------------------

def _json(raw: str) -> dict[str, Any]:
    text = re.sub(r"^```(?:json)?|```$", "", (raw or "").strip(), flags=re.MULTILINE).strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _ask(prompt: str, picture: bytes, use: Callable[[dict[str, Any]], Any]) -> Any:
    """Two tries. An answer of the wrong form is no answer."""
    for last in (False, True):
        try:
            return use(_json(ollama_generate(prompt, 300, picture, config.WALL_MODEL, timeout=600)))
        except (ValueError, KeyError, TypeError) as e:
            if last:
                raise Unclear("the model at home gave no answer that I can use") from e
    raise AssertionError


def _day(answer: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    lines = answer["entries"]
    if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
        raise ValueError("no list of entries")
    number = str(answer.get("number") or "").strip()
    return number, tuple(t for x in lines if (t := " ".join(x.split())[:120]) and t != number)


SHARP = 1500        # pixels from the first day of a week to the last


def look(photo: Path, show: Callable[[str], None] = print) -> tuple[list[Box], bool]:
    """All days of the board, and whether the photo is sharp enough to trust it with the thin things."""
    grey = board.open_grey(photo)
    view, rows = board.find(grey)
    (left, _), (right, _) = board.see(view, 0, 0), board.see(view, 1, 0)
    sharp = abs(right - left) / grey.width * board.width_of(photo) >= SHARP
    ink = board.colors(photo, view, grey, rows)
    marks = [board.marks(ink.box(*divmod(i, board.COLUMNS))) for i in range(board.COLUMNS * rows)]
    boxes = []
    for picture, mark, boxed in zip(board.cut(photo, view, grey, rows), marks, board.drawn([m.frame for m in marks]), strict=True):
        number, lines = _ask(DAY_PROMPT, picture, _day)
        boxes.append(Box(number, lines, boxed, bool(lines) and mark.on_the_line))
        if len(boxes) % board.COLUMNS == 0:
            show(f"[wall] read {len(boxes)} of {board.COLUMNS * rows} days")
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


def _key(row: dict[str, Any]) -> tuple[str, str]:
    return row["day"], _plain(row["written"])


def compare(rows: list[dict[str, Any]], before: list[dict[str, Any]], first: date, last: date) -> dict[str, list]:
    """Against the last reading that a person checked, for the days that both show."""
    old = Counter(_key(r) for r in before)
    now = Counter(_key(r) for r in rows)
    return {"new": [r for r in rows if not old[_key(r)]],
            "gone": [r for r in before if first.isoformat() <= r["day"] <= last.isoformat() and not now[_key(r)]]}


def _write(name: str, data: Any) -> Path:
    config.WALL_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = config.WALL_DIR / name
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, width=120)
    os.replace(tmp, path)
    return path


def _load(name: str) -> dict[str, Any]:
    try:
        return yaml.safe_load((config.WALL_DIR / name).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}


def read(photo: Path, today: date | None = None) -> dict[str, Any]:
    """Writes the reading for a person to check. Nothing is added here."""
    rules = load_rules()
    boxes, sharp = look(photo)
    before = _load("checked.yaml").get("entries") or []
    first, entries, questions = interpret(boxes, today or datetime.now(_tz()).date(), rules, before)
    if not sharp:
        questions.append("The photo is small. Is every box around a number in the list? A closer photo shows them better.")
    last = first + timedelta(days=len(boxes) - 1)
    rows = [e.row() for e in entries]
    change = compare(rows, before, first, last)
    reading = {"first": first.isoformat(), "last": last.isoformat(), "questions": questions, **change, "entries": rows}
    path = _write("reading.yaml", reading)
    print(f"[wall] {first:%B} {first.day} to {last:%B} {last.day}: {len(rows)} entries, {len(change['new'])} new, "
          f"{len(change['gone'])} gone, {len(questions)} questions")
    print(f"[wall] look at {path} and correct it there. Nothing was added yet")
    return reading


def _by_hand(row: dict[str, Any]) -> dict[str, Any]:
    """An entry that a person may have written. YAML takes 14:00 for a number, and a day for a date."""
    try:
        out = {**row, "day": date.fromisoformat(str(row["day"])).isoformat(), "title": str(row["title"]), "written": str(row.get("written") or row["title"])}
        for k in ("from", "to"):
            if out.get(k) is not None:
                at = f"{out[k] // 60:02}:{out[k] % 60:02}" if isinstance(out[k], int) else str(out[k])
                out[k] = f"{time.fromisoformat(at):%H:%M}"
        return out
    except (KeyError, ValueError, TypeError, AttributeError) as e:
        raise Unclear(f"an entry in reading.yaml has the wrong form: {row}. Nothing was added") from e


def add() -> tuple[int, int]:
    """(added, already there). Only what the checked file says is new, and only once."""
    reading = _load("reading.yaml")
    if not reading:
        raise Unclear("there is no reading to add")
    first, last = date.fromisoformat(reading["first"]), date.fromisoformat(reading["last"])
    # The person may have changed the list, so what is new is worked out again.
    rows = [_by_hand(r) for r in reading.get("entries") or []]
    before = _load("checked.yaml").get("entries") or []
    there, tz = on_the_calendar(first, last), _tz()
    outside = [r for r in before if not first.isoformat() <= r["day"] <= last.isoformat()]
    done = [r for r in before if r not in outside and _key(r) in {_key(x) for x in rows}]
    added = already = 0
    for r in compare(rows, before, first, last)["new"]:
        day, start = date.fromisoformat(r["day"]), r.get("from")
        if (r["day"], _plain(r["title"]), start) in there:
            already += 1
        else:
            if start:
                begin = datetime.combine(day, time.fromisoformat(start), tz)
                end = datetime.combine(day, time.fromisoformat(r["to"]), tz) if r.get("to") else begin + timedelta(hours=1)
                when = {"start_date_time": begin.isoformat(), "end_date_time": end.isoformat()}
            else:
                when = {"start_date": day.isoformat(), "end_date": (day + timedelta(days=1)).isoformat()}
            ha.call_service("calendar", "create_event", {
                "entity_id": config.WALL_CALENDAR_ENTITY, "summary": r["title"], "description": "From the calendar on the wall", **when})
            added += 1
        done.append(r)
        if not config.SAVE_ONLY:                    # after each one, so that a break in the middle adds nothing twice
            _write("checked.yaml", {"entries": [*outside, *done]})
    if not config.SAVE_ONLY:
        _write("checked.yaml", {"entries": [*outside, *done]})
    return added, already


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
        added, already = add()
        print(f"[wall] added {added}, {already} were there already")
        for r in _load("reading.yaml").get("gone") or []:
            print(f"[wall] no longer on the wall, please delete it yourself: {r['day']} {r['title']}")
    except (Unclear, board.NoTable) as e:
        sys.exit(f"[wall] {e}")


if __name__ == "__main__":
    main()
