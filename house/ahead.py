"""Looking ahead: tomorrow's weather, the school calendar and the pantry.

Everything is read from Home Assistant, by pure code, with no model. It is used
twice: once a day the lead gets a short evening message about tomorrow, which
never leaves the house, and the morning planner gets a few plain facts.
See docs/LOOKING_AHEAD.md. Off unless the house has an "ahead" file.
"""

from __future__ import annotations

import json
import os
import re
import textwrap
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from time import monotonic
from typing import Any

import httpx
import yaml

from app import untrusted
from app.policy import Policy
from house import config, events, ha, scrub, todo

MAX_LINE = 220
MAX_LOW = 4                             # names that surely fit on one line
TIME_TO_READ_S = 30                     # taps wait behind this, so a slow Home Assistant does not get longer
DAYS_FOR_CLOUD = 4                      # today and three more, so that Friday knows about Monday
SAY_AGAIN = timedelta(days=7)           # when something is still low after it was mentioned

# Home Assistant's own words for the weather, worst first. Nothing else is passed on.
_CONDITIONS = (
    "exceptional", "hail", "lightning-rainy", "lightning", "snowy", "snowy-rainy", "pouring", "rainy", "windy",
    "windy-variant", "fog", "cloudy", "partlycloudy", "sunny", "clear-night",
)
_WORTH_SAYING = {
    "exceptional": "Unusual weather", "hail": "Hail", "lightning-rainy": "Thunderstorms", "lightning": "Lightning",
    "snowy": "Snow", "snowy-rainy": "Snow and rain", "pouring": "Heavy rain", "rainy": "Rain", "windy": "Wind",
    "windy-variant": "Wind",
}

# What a school calendar entry means. A title counts only if every part of it is
# listed here. Anything else ("No School Board Meeting", "No School - Grades 6-8",
# "Reminder: no school Friday") is quoted to the lead and nothing more.
_REASON = (
    r"(?:(?:the )?(?:presidents?['\u2019]?s?['\u2019]?|mlk|(?:dr\.? )?martin luther king(?:,? jr\.?)?|memorial|labor|veterans?['\u2019]?"
    r"|indigenous peoples?['\u2019]?s?|columbus|thanksgiving|christmas|new year['\u2019]?s|independence|juneteenth)(?: day| eve)?"
    r"|juneteenth|good friday|easter monday|(?:federal |state |legal |school )?holiday|snow day"
    r"|(?:teacher|staff|professional)s?['\u2019]? (?:work|workshop|planning|training|in-?service|learning|development|grading)(?: day)?"
    r"|(?:professional development|in-?service|lid|grading|records|pd)(?: day)?|(?:parent[-/ ]teacher )?conferences?(?: day)?)"
)
_OFF = (
    rf"(?:(?:all )?schools? (?:is |are |will be )?closed|no[- ]school(?: day)?(?: for (?:all )?students)?(?: {_REASON})?"
    rf"|no (?:classes|students)(?: {_REASON})?|non-?(?:student|school) day|student holiday"
    r"|(?:winter|spring|fall|autumn|summer|mid-?winter|thanksgiving|christmas|easter|holiday) (?:break|recess|vacation)"
    r"(?: (?:begins|starts))?)"
)
_CLOCK = r"(?: (?:at )?\d{1,2}(?::\d\d)?(?: ?[ap]\.?m\.?)?)?"
_PARTS = {kind: re.compile(rf"{rx}[.!]?", re.IGNORECASE) for kind, rx in (
    ("reason", _REASON),
    ("no_school", _OFF),
    ("early_release", rf"(?:early[- ](?:release|dismissal|out)|half[- ]day|minimum day)(?: day)?(?: for (?:all )?students)?{_CLOCK}"),
    ("late_start", rf"(?:late[- ]start|delayed (?:start|opening)|(?:\d|one|two|three)[- ]hours? (?:late(?: start)?|delay))(?: day)?{_CLOCK}"),
)}
_BETWEEN = re.compile(r"\s+[-/]+\s+|\s*[\u2013\u2014;:(),](?!\d)\s*")
_RESUMES = re.compile(r"\b(?:resum\w*|return\w*|re-?opens?|back|first day|begins?|starts?)\b", re.IGNORECASE)
_SAYS = {
    "no_school": "No school tomorrow", "early_release": "School ends early tomorrow", "late_start": "School starts late tomorrow",
}


@dataclass
class Entry:
    first: date
    last: date
    kind: str           # a key of _SAYS, "reason" (a holiday, say, with no word about school) or "other"
    title: str          # written by outsiders, for the lead's eyes only. Empty if it was not safe to show


@dataclass
class Ahead:
    unit: str = ""
    weather: dict[date, dict[str, Any]] = field(default_factory=dict)
    school: dict[str, list[Entry]] = field(default_factory=dict)        # by calendar, only those that were read
    low: dict[str, str] = field(default_factory=dict)                   # entity id -> name
    unsure: dict[str, str] = field(default_factory=dict)                # the same, for a pantry item not read
    unread: list[str] = field(default_factory=list)                     # other sources, in words for the lead


class _NoRepeats(yaml.SafeLoader):
    """YAML keeps the last of two entries with one name and drops the first in
    silence. Here that could be the line that keeps a school's name at home."""

    def construct_mapping(self, node, deep=False):
        names = [self.construct_object(key, deep=True) for key, _ in node.value]
        if len(set(names)) != len(names):
            raise ValueError(f"the ahead file has the same name twice near line {node.start_mark.line + 1}")
        return super().construct_mapping(node, deep)


def load_config() -> dict[str, Any]:
    """Empty when the house has no such file."""
    if not config.AHEAD_PATH.exists():
        return {}
    data = yaml.load(config.AHEAD_PATH.read_text(encoding="utf-8"), Loader=_NoRepeats)  # noqa: S506   (a SafeLoader)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("ahead file has the wrong shape")
    return data


def stays_home(entity_ids: list[str]) -> set[str]:
    """School calendars are not mirrored, because their names say which school it
    is. If the file cannot be read, that goes for every calendar but the family's,
    which has a setting of its own that says to share it."""
    try:
        return set(_named(load_config(), "school_calendars"))
    except Exception:  # noqa: BLE001
        return {e for e in entity_ids if e.startswith("calendar.") and e != config.CALENDAR_ENTITY}


def kind_of(title: str) -> str:
    kinds = set()
    for part in filter(None, _BETWEEN.split(re.sub(r",(?= jr\b)", "", title, flags=re.IGNORECASE))):
        kinds.add(next((k for k, rx in _PARTS.items() if rx.fullmatch(part)), "other"))
    plain = kinds - {"reason"}
    return plain.pop() if len(plain) == 1 else "other" if plain or not kinds else "reason"


def _local(value: str, tz) -> datetime:
    at = datetime.fromisoformat(value)
    return at.astimezone(tz) if at.tzinfo else at.replace(tzinfo=tz)


def _forecast_day(stamp: str, kind: str, tz) -> date:
    """A daily row is about its own date. In the finer forecasts a day runs from
    6 PM the evening before, so that snow overnight counts for the morning."""
    at = datetime.fromisoformat(stamp)
    if kind == "daily":
        return at.date() if at.time() == time() else _local(stamp, tz).date()
    return (_local(stamp, tz) + timedelta(hours=6)).date()


def _weather(cfg: dict[str, Any], tz, in_time) -> tuple[str, dict[date, dict[str, Any]]]:
    """One line per day, from a daily, twice daily or hourly forecast."""
    entity, kind = str(cfg["weather"]), str(cfg.get("forecast") or "daily")
    state = ha.get_state(entity)
    unit = str(((state or {}).get("attributes") or {}).get("temperature_unit") or "")[-1:].upper()
    if unit not in ("F", "C"):
        raise ValueError("no temperature unit")
    days: dict[date, dict[str, list]] = {}
    in_time()
    for row in ha.get_forecast(entity, kind) or []:
        day = days.setdefault(_forecast_day(row["datetime"], kind, tz), {"sky": [], "temps": [], "rain": []})
        if row.get("condition") in _CONDITIONS:
            day["sky"].append(row["condition"])
        day["temps"] += [t for t in (row.get("temperature"), row.get("templow")) if isinstance(t, (int, float))]
        if isinstance(row.get("precipitation_probability"), (int, float)):
            day["rain"].append(row["precipitation_probability"])
    if not days:
        raise ValueError("empty forecast")
    if kind != "daily" and len(days) > 1:
        del days[max(days)]                     # it may stop in the middle of that day
    return unit, {
        day: {
            **({"sky": min(got["sky"], key=_CONDITIONS.index)} if got["sky"] else {}),
            **({"high": round(max(got["temps"])), "low": round(min(got["temps"]))} if got["temps"] else {}),
            **({"rain_chance": round(max(got["rain"]))} if got["rain"] else {}),
        }
        for day, got in days.items()
    }


def _entry(event: dict[str, Any], tz) -> Entry:
    start, end = event["start"], event["end"]
    if start.get("date"):               # an all-day entry ends on the day after its last day
        first, last = date.fromisoformat(start["date"]), date.fromisoformat(end["date"]) - timedelta(days=1)
    else:
        begins, ends = _local(start["dateTime"], tz), _local(end["dateTime"], tz)
        first, last = begins.date(), max(begins, ends - timedelta(seconds=1)).date()
    title = " ".join(untrusted.canonicalize(str(event.get("summary") or ""))[0].split())
    if untrusted.scan(title) or untrusted.has_link(title):
        return Entry(first, max(first, last), "other", "")
    return Entry(first, max(first, last), kind_of(title), title[:60])


def _is_low(entity: str, rule: dict[str, Any]) -> bool:
    state = str((ha.get_state(entity) or {}).get("state", ""))
    if state in ("", "unknown", "unavailable"):
        raise ValueError("no state")
    if "low_when" in rule:
        word = {True: "on", False: "off"}.get(rule["low_when"], rule["low_when"])   # YAML reads on as True
        return state == str(word)
    return float(state) < float(rule["below"])


def _calendar(entity: str, now: datetime, in_time) -> list[Entry]:
    if (ha.get_state(entity) or {}).get("state", "unavailable") == "unavailable":
        raise ValueError("no such calendar")
    start = datetime.combine(now.date() - timedelta(days=4), time(), now.tzinfo)
    in_time()
    found = ha.get_calendar_events(entity, start.isoformat(), (start + timedelta(days=11)).isoformat())
    return [_entry(e, now.tzinfo) for e in found]


def _named(cfg: dict[str, Any], key: str) -> dict[str, Any]:
    value = {} if cfg.get(key) is None else cfg[key]
    if not isinstance(value, dict):
        raise ValueError(f"{key} in the ahead file must be a list of 'entity: ...' lines without dashes")
    return value


def read(cfg: dict[str, Any], now: datetime) -> Ahead:
    """Each source by itself, so that one that is broken does not hide the rest.
    If Home Assistant cannot be reached at all, that is raised instead."""
    out, stop_at = Ahead(), monotonic() + TIME_TO_READ_S

    def in_time() -> None:              # asked before each request, which has a time limit of its own
        if monotonic() > stop_at:
            raise TimeoutError

    def attempt(what: str, get) -> Any:
        try:
            in_time()
            return get()
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[ahead] {what} not read: {type(e).__name__}")
            return None

    if cfg.get("weather"):
        if got := attempt("weather", lambda: _weather(cfg, now.tzinfo, in_time)):
            out.unit, out.weather = got
        else:
            out.unread.append("the weather")
    for entity, label in _named(cfg, "school_calendars").items():
        entries = attempt("a school calendar", lambda e=entity: _calendar(e, now, in_time))
        if entries is None:
            out.unread.append(f"the school calendar{f' for {label}' if label else ''}")
        else:
            out.school[entity] = entries
    for entity, rule in _named(cfg, "pantry").items():
        name = str((rule.get("name") if isinstance(rule, dict) else rule) or entity)
        low = attempt("a pantry item", lambda e=entity, r=rule: _is_low(e, r))
        if low is None:
            out.unsure[entity] = name
        elif low:
            out.low[entity] = name
    return out


def for_cloud(now: datetime) -> dict[str, Any] | None:
    """What the planner may know: numbers, words from fixed lists, and the names
    that the house gave its pantry items. No words from a school's calendar."""
    cfg = load_config()
    if not cfg:
        return None
    seen, days = read(cfg, now), []
    calendars = _named(cfg, "school_calendars")
    for n in range(DAYS_FOR_CLOUD):
        day = now.date() + timedelta(days=n)
        row = {"date": day.isoformat(), "weekday": day.strftime("%A")}
        if day in seen.weather:
            row["weather"] = {**seen.weather[day], "unit": seen.unit}
        kinds = [{e.kind for e in entries if e.first <= day <= e.last} - {"reason"} for entries in seen.school.values()]
        # Only when nothing else is on the calendar that day, since that may say otherwise, and
        # when every calendar says the same: which child goes where is not known there.
        if len(kinds) == len(calendars) > 0 and day.weekday() < 5 and len(kinds[0]) == 1 and all(
            k == kinds[0] and k != {"other"} for k in kinds
        ):
            row["school"] = next(iter(kinds[0]))
        days.append(row)
    return {"days": days, "running_low": sorted(seen.low.values())}


def _weather_line(seen: Ahead, extremes: dict[str, str], today: date, finer: bool) -> str | None:
    """Only what is new or needs something. Frost in January is not news, so
    `extremes` holds the last day that was known to have it, and is updated."""
    tomorrow = today + timedelta(days=1)
    then, said = seen.weather.get(tomorrow, {}), []
    sky = then.get("sky")
    if sky in _WORTH_SAYING and (sky != "rainy" or then.get("rain_chance", 100) >= 50):
        said.append(_WORTH_SAYING[sky])
    frost, heat = (32, 95) if seen.unit == "F" else (0, 35)
    for name, is_so in (("Frost", then.get("low", frost + 1) <= frost), ("Heat", then.get("high", heat - 1) >= heat)):
        if is_so:
            if extremes.get(name) != today.isoformat():
                said.append(name.lower() if said else name)
            extremes[name] = tomorrow.isoformat()
    if not said:
        return None
    temps = f", {then['low']} to {then['high']} °{seen.unit}" if "high" in then else ""
    return f"{' and '.join(said)} expected {'tonight or ' if finer else ''}tomorrow{temps}."


def _school_lines(label: str | None, entries: list[Entry], today: date) -> list[str]:
    tomorrow, lines = today + timedelta(days=1), []
    where = f" ({label})" if label else ""
    school_day_before = today if today.weekday() < 5 else today - timedelta(days=today.weekday() - 4)
    there = [e for e in entries if e.first <= tomorrow <= e.last]
    before = [e for e in entries if e.kind == "no_school" and e.first <= school_day_before <= e.last]
    other = [e for e in there if e.kind == "other"]
    quoted = [e for e in there if e.kind == "reason" and e.first == tomorrow]
    known = [e for e in there if e.kind in _SAYS] if tomorrow.weekday() < 5 else []
    at_odds = len({e.kind for e in known}) > 1
    # Each day off, but not each day of a long break.
    news = known if at_odds else [e for e in known if e.title not in {b.title for b in before}]
    if other or at_odds:                            # it may say otherwise, so let the lead judge
        quoted = news + [e for e in other if news or e.first == tomorrow] + quoted
    else:
        lines += [f"{_SAYS[e.kind]}{where}. The calendar says \"{e.title}\"." for e in news]
        over = [e for e in before if e.first < e.last]
        restart_is_later = any(e.first > tomorrow and _RESUMES.search(e.title) for e in entries)
        if over and tomorrow.weekday() < 5 and not (quoted or restart_is_later or any(e.kind == "no_school" for e in known)):
            lines.append(f"\"{over[0].title}\" is over on the calendar, so school should be on again tomorrow{where}.")
    titles = [f'"{e.title}"' for e in quoted if e.title]
    if titles:
        more = f", and {len(titles) - 2} more" if len(titles) > 2 else ""
        lines.append(f"On the school calendar tomorrow{where}: {', '.join(titles[:2])}{more}.")
    if any(not e.title for e in quoted):
        lines.append(f"I left out an entry on the school calendar{where} that looks unsafe. Please look there.")
    return lines


def _list(names: list[str], most: int = 4) -> str:
    """At most so many names, each cut to size, and a count of the rest."""
    more = [f"{len(names) - most} more"] if len(names) > most else []
    names = [textwrap.shorten(n, 40, placeholder="…") for n in names[:most]] + more
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _load_state() -> dict[str, Any]:
    """A file that cannot be read counts as empty: at worst something is said twice."""
    def dated(value: dict[str, str]) -> dict[str, str]:
        return {str(k): date.fromisoformat(v).isoformat() for k, v in value.items()}

    try:
        state = json.loads(config.AHEAD_STATE_PATH.read_text(encoding="utf-8"))
        return {"sent": str(state["sent"]), "told": dated(state["told"]), "extremes": dated(state["extremes"])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"sent": "", "told": {}, "extremes": {}}


def _save_state(state: dict[str, Any]) -> None:
    config.AHEAD_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.AHEAD_STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, config.AHEAD_STATE_PATH)


def _evening(cfg: dict[str, Any], policy: Policy, today: date) -> time | None:
    at = cfg.get("tonight_at")
    if at is None:
        return None
    # YAML reads an unquoted 19:00 as 1140
    at = time(*divmod(at, 60)) if isinstance(at, int) else time.fromisoformat(str(at))
    if at.hour < 12 or policy.in_quiet_hours(datetime.combine(today, at, policy.tz)):
        raise ValueError('tonight_at must be a time like "19:00", after noon and before quiet hours')
    return at


def _message(cfg: dict[str, Any], seen: Ahead, state: dict[str, Any], tmap: scrub.TokenMap, today: date):
    """(lines, buttons). Also notes in the state what is now told."""
    tomorrow, lines, buttons = today + timedelta(days=1), [], []
    for entity, entries in seen.school.items():
        lines += _school_lines(cfg["school_calendars"][entity], entries, today)
    if weather := _weather_line(seen, state["extremes"], today, cfg.get("forecast") not in (None, "daily")):
        lines.append(weather)
    unread = [*seen.unread, *seen.unsure.values()]
    if seen.weather and not {"sky", "low"} <= seen.weather.get(tomorrow, {}).keys():
        unread.insert(0, "the weather for tomorrow")
    if todo.is_on():
        try:
            soon = todo.soon(tmap, today)
            for when, due in (("Still open today", today), ("Due tomorrow", tomorrow)):
                if titles := [textwrap.shorten(s["title"], 70, placeholder="…") for s in soon if s["due"] == due.isoformat()]:
                    more = f"; and {len(titles) - 2} more" if len(titles) > 2 else ""
                    lines.append(f"{when}: {'; '.join(titles[:2])}{more}")
            buttons = todo.as_buttons(soon)
        except Exception as e:  # noqa: BLE001
            print(f"[ahead] to-do list not read: {type(e).__name__}")
            unread.append("the to-do list")
    told = {k: v for k, v in state["told"].items() if k in seen.low or k in seen.unsure}
    fresh = [k for k in seen.low if k not in told or today - date.fromisoformat(told[k]) >= SAY_AGAIN]
    if fresh:
        lines.append(f"Running low: {_list([seen.low[k] for k in fresh], MAX_LOW)}.")
        fresh = fresh[:MAX_LOW]                             # the rest is told on the next evening
        try:
            where = str((ha.get_state(str(cfg["lead"])) or {}).get("state")) if cfg.get("lead") else "home"
        except httpx.HTTPError:
            where = "home"
        if where not in ("home", "unknown", "unavailable", "None", ""):
            lines.append("You're still out, so you could pick that up on the way home.")
    state["told"] = told | {k: today.isoformat() for k in fresh}
    if unread:
        lines.append(f"I couldn't read {_list(unread)} tonight.")
    return [textwrap.shorten(line, MAX_LINE, placeholder="…") for line in lines], buttons


def _notification(lines: list[str], buttons: list[dict[str, str]]) -> dict[str, Any]:
    return {"title": "hearthbeat · tomorrow", "message": "\n".join(f"• {line}" for line in lines),
            **({"data": {"actions": buttons}} if buttons else {})}


def preview(policy: Policy, tmap: scrub.TokenMap) -> dict[str, Any] | None:
    """Tonight's message as it stands now, at any hour and as if nothing had been
    told before. Changes nothing. None if there is nothing to say or it is off."""
    now, cfg = datetime.now(policy.tz), load_config()
    if _evening(cfg, policy, now.date()) is None:
        return None
    lines, buttons = _message(cfg, read(cfg, now), {"told": {}, "extremes": {}}, tmap, now.date())
    return _notification(lines, buttons) if lines else None


def tonight(policy: Policy, tmap: scrub.TokenMap) -> str:
    """Once each evening, tell the lead what tomorrow needs. Says nothing when
    there is nothing. Called on every poller round; returns what it did."""
    now = datetime.now(policy.tz)
    today, cfg = now.date(), load_config()
    at = _evening(cfg, policy, today)
    if at is None or now.time() < at or policy.in_quiet_hours(now):
        return "not_now"
    before = _load_state()
    if before["sent"] == today.isoformat():
        return "already"
    state = {"sent": today.isoformat(), "told": before["told"], "extremes": dict(before["extremes"])}
    lines, buttons = _message(cfg, read(cfg, now), state, tmap, today)
    if policy.in_quiet_hours(datetime.now(policy.tz)):          # reading can take a while
        return "not_now"
    _save_state(state)                  # first, so that a lost answer cannot repeat it
    if not lines:
        return "nothing_to_say"
    try:
        ha.call_service("notify", config.NOTIFY_SERVICE, _notification(lines, buttons))
    except httpx.HTTPError as e:
        refused = isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500
        if refused or isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
            _save_state(before)         # it surely did not arrive, so try again
        raise
    events.emit("evening_look_ahead", lines=len(lines))
    return "sent"
