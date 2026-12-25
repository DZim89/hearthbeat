"""Things to do, on one Home Assistant to-do list, with Done and Undo.

A fact that asks somebody to do something goes on the list once. It is done when
it is crossed out in Home Assistant or with the Done button on the morning
briefing, and Undo puts it back. What is done is not brought up again.
See docs/DONE_AND_UNDO.md. Off unless TODO_ENTITY is set.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import date, timedelta
from typing import Any

import httpx

from app import untrusted
from house import config, ha, scrub

DONE = "HEARTH_DONE_"
UNDO = "HEARTH_UNDO_"
FAMILY = "[[FAMILY]]"

MAX_NEW = 10                    # per briefing, so that one odd plan cannot flood the list
TIME_FOR_LIST_S = 20            # the lead's briefing waits for the list, but not for long
AFTER_DONE = timedelta(days=3)  # how long a done thing without a date stays quiet

# Words that change from one day's sentence to the next, or fit anything.
_SMALL = frozenset(
    "a an and any are as at back be before bring but by can do does due for from get hand has have if in into is it "
    "its last make must need needs new no not of off on or out over pack please remember return school send sign "
    "signed so still take that the their them then there this to today tomorrow tonight turn up want was we will "
    "with you your monday tuesday wednesday thursday friday saturday sunday morning afternoon evening night "
    "week".split()
)
_WHEN = re.compile(
    r"\$\s?\d[\d.,]*|\b\d{1,2}(?::\d\d)?\s*[ap]\.?m\b\.?|\b\d{1,2}:\d\d\b|\b\d{1,2}/\d{1,2}(?:/\d+)?\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b",
    re.IGNORECASE,
)


def is_on() -> bool:
    return bool(config.TODO_ENTITY)


def _load() -> list[dict[str, Any]]:
    try:
        rows = json.loads(config.TODO_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or not all(
        isinstance(r, dict) and all(isinstance(r.get(k), str)
                                    for k in ("id", "list", "who", "text", "due", "added", "uid", "done_on"))
        for r in rows
    ):
        raise ValueError("to-do file has the wrong shape")
    return [r for r in rows if r["list"] == config.TODO_ENTITY]     # another list's items say nothing here


def _save(rows: list[dict[str, Any]]) -> None:
    config.TODO_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.TODO_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    os.replace(tmp, config.TODO_PATH)


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _words(text: str) -> set[str]:
    words = set(re.findall(r"[^\W\d_]{2,}|\d+", _WHEN.sub(" ", text.lower()))) - _SMALL
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words}


def _alike(one: str, other: str) -> bool:
    """Whether two sentences ask for the same thing. Strict, because a repeated
    reminder is better than a lost one."""
    a, b = _words(one), _words(other)
    if a == b:
        return bool(a) or one.lower() == other.lower()
    numbers = [{w for w in words if w.isdigit()} for words in (a, b)]
    if all(numbers) and numbers[0] != numbers[1]:
        return False                                    # chapter 3 is not chapter 4
    return len(a & b) / len(a | b) >= 0.75


def _same(row: dict[str, Any], who: str, text: str, due: date | None, today: date) -> bool:
    """Whether a fact worded anew today is one that was on the list before."""
    old_due, done_on = _day(row["due"]), _day(row["done_on"])
    if row["who"] != who or (old_due and due and old_due != due):
        return False
    if done_on and not (old_due and due) and today - done_on > AFTER_DONE:
        return False                                    # it may well be needed again
    return _alike(row["text"], text)


def _read(item: Any, tmap: scrub.TokenMap) -> tuple[str, str, date | None] | None:
    """(who, text, due) of a fact that asks for something, or None."""
    if not isinstance(item, dict) or item.get("to_do") is not True:
        return None
    about, text = item.get("about"), item.get("text")
    if not (isinstance(about, list) and len(about) == 1 and isinstance(text, str)):
        return None
    text = " ".join(untrusted.canonicalize(text)[0].split())
    if not 0 < len(text) <= 200 or untrusted.scan(text) or untrusted.has_link(text):
        return None
    text, known = scrub.apply_map(text, tmap)[0], tmap.tokens() | {FAMILY}
    if str(about[0]) not in known or not set(scrub.TOKEN_RE.findall(text)) <= known:
        return None
    return str(about[0]), text, _day(item.get("due"))


def _title(row: dict[str, Any], tmap: scrub.TokenMap) -> str:
    text = row["text"] if row["who"] == FAMILY else f"{row['who']}: {row['text']}"
    return scrub.rehydrate(text, tmap)


def _with_state(rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Each row with what the list says now: open, done, or gone (someone
    deleted it, which also means that it needs no more attention)."""
    by_uid = {i.get("uid"): i.get("status") for i in ha.get_todo_items(config.TODO_ENTITY)}
    names = {"needs_action": "open", "completed": "done"}
    states = [names.get(by_uid.get(r["uid"]), "gone") for r in rows]
    if len(rows) > 1 and set(states) == {"gone"}:
        states = ["open"] * len(rows)                   # not many deletions but a new or broken list
    # A row without a uid was added but not found again: assume that it is open.
    return [(r, state if r["uid"] else "open") for r, state in zip(rows, states, strict=True)]


def _last_day(row: dict[str, Any]) -> date:
    return max(_day(row[k]) or date.min for k in ("due", "added", "done_on"))


def without_done(items: Any, tmap: scrub.TokenMap, today: date) -> Any:
    """Today's facts, less those that somebody has already dealt with. Called
    each morning, so it also notes the day on which a thing was first seen done."""
    rows, over = [], []
    for row, state in _with_state(_load()):
        row["done_on"] = "" if state == "open" else row["done_on"] or today.isoformat()
        still_wanted = state == "open" and not row["due"]
        if not still_wanted and today - _last_day(row) > timedelta(days=60):
            continue                                    # long past, so it can be forgotten
        rows.append(row)
        if state != "open":
            over.append(row)
    _save(rows)
    if not isinstance(items, list):
        return items
    return [
        i for i in items
        if (found := _read(i, tmap)) is None or not any(_same(r, *found, today) for r in over)
    ]


def add_new(items: Any, tmap: scrub.TokenMap, today: date) -> int:
    """Put today's new things to do on the list. Returns how many."""
    stop_at = time.monotonic() + TIME_FOR_LIST_S
    rows, added = _find_uids(_load(), tmap), 0          # from a morning that was cut short
    for item in items if isinstance(items, list) else []:
        found = _read(item, tmap)
        if found is None or added >= MAX_NEW or time.monotonic() > stop_at:
            continue
        who, text, due = found
        if due and not today <= due <= today + timedelta(days=366):
            continue
        if any(_same(r, who, text, due, today) for r in rows):
            continue
        row = {"id": uuid.uuid4().hex[:12], "list": config.TODO_ENTITY, "who": who, "text": text, "uid": "",
               "due": due.isoformat() if due else "", "added": today.isoformat(), "done_on": ""}
        rows.append(row)
        _save(rows)                                     # first, so an answer that is lost adds it once
        try:
            ha.call_service("todo", "add_item", {
                "entity_id": config.TODO_ENTITY, "item": _title(row, tmap),
                **({"due_date": row["due"]} if due else {})})
            added += 1
        except httpx.HTTPStatusError as e:              # refused, and the others may not be
            print(f"[todo] one item refused: {e.response.status_code}")
            rows.remove(row)
        except httpx.HTTPError as e:
            print(f"[todo] no answer for one item: {type(e).__name__}")
    _save(rows)
    _save(_find_uids(rows, tmap))
    return added


def _find_uids(rows: list[dict[str, Any]], tmap: scrub.TokenMap) -> list[dict[str, Any]]:
    """Learn which entries on the list are ours, newest first. A row whose entry
    is not there was never added, and is dropped so that it is tried again."""
    if all(r["uid"] for r in rows):
        return rows
    known = {r["uid"] for r in rows}
    items = ha.get_todo_items(config.TODO_ENTITY)[::-1]
    for row in rows:
        if not row["uid"]:
            ours = (_title(row, tmap), row["due"])
            row["uid"] = next(
                (i["uid"] for i in items
                 if (i.get("summary"), (i.get("due") or "")[:10]) == ours and i.get("uid") not in known), "") or ""
            known.add(row["uid"])
    return [r for r in rows if r["uid"]]


def soon(tmap: scrub.TokenMap, today: date) -> list[dict[str, str]]:
    """What is open and due today or tomorrow, soonest first."""
    near = [
        r for r, state in _with_state(_load())
        if state == "open" and r["uid"] and (due := _day(r["due"])) and today <= due <= today + timedelta(days=1)
    ]
    near.sort(key=lambda r: r["due"])
    return [{"id": r["id"], "due": r["due"], "title": _title(r, tmap)} for r in near]


def as_buttons(near: list[dict[str, str]]) -> list[dict[str, str]]:
    """A Done button for what is due soonest. A phone shows three at most."""
    return [{"action": f"{DONE}{r['id']}", "title": f"Done: {r['title']}"[:60]} for r in near[:3]]


def buttons(tmap: scrub.TokenMap, today: date) -> list[dict[str, str]]:
    return as_buttons(soon(tmap, today))


def for_cloud(today: date) -> dict[str, list[dict[str, str]]]:
    """What the planner may know: only what it wrote itself, in tokens, and
    whether it is done. Nothing that a person typed on the list ever leaves."""
    out: dict[str, list[dict[str, str]]] = {"open": [], "done": []}
    for row, state in _with_state(_load()):
        if row["due"]:
            matters = today - _last_day(row) <= timedelta(days=7)
        else:
            matters = state == "open" or today - (_day(row["done_on"]) or today) <= AFTER_DONE
        if matters:
            out["open" if state == "open" else "done"].append(
                {"who": row["who"], "text": row["text"], "due": row["due"]})
    return {k: v[-20:] for k, v in out.items()}


def answer(tap: str, tmap: scrub.TokenMap) -> dict[str, Any] | None:
    """Act on a Done or Undo tap. Returns the notification to send back."""
    prefix = next((p for p in (DONE, UNDO) if tap.startswith(p)), None)
    row = next((r for r in _load() if prefix and r["id"] == tap.removeprefix(prefix)), None)
    if row is None:
        return None
    title, (_, state) = _title(row, tmap), _with_state([row])[0]
    if state == "gone":
        return {"title": "hearthbeat", "message": f"That one is no longer on the list: {title}"}
    if not row["uid"]:
        raise ValueError("not found on the list")
    ha.call_service("todo", "update_item", {
        "entity_id": config.TODO_ENTITY, "item": row["uid"],
        "status": "completed" if prefix == DONE else "needs_action"})
    if prefix == UNDO:
        return {"title": "hearthbeat · back on the list", "message": title}
    return {"title": "hearthbeat · done", "message": title,
            "data": {"actions": [{"action": f"{UNDO}{row['id']}", "title": "Undo"}]}}
