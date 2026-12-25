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
import uuid
from datetime import date, timedelta
from typing import Any

from app import untrusted
from house import config, ha, scrub

DONE = "HEARTH_DONE_"
UNDO = "HEARTH_UNDO_"

# Words that change from one day's sentence to the next, or fit anything.
_SMALL = frozenset(
    "a an and any are as at back be before bring but by can do does due for from get has have if in into is it its "
    "last make must need needs new no not of off on or out over pack please remember return send sign signed so "
    "still take that the their them then there this to today tomorrow tonight turn up want was we will with you "
    "your monday tuesday wednesday thursday friday saturday sunday morning afternoon evening night week".split()
)
_WHEN = re.compile(
    r"\b\d{1,2}(?::\d\d)?\s*[ap]\.?m\b\.?|\b\d{1,2}:\d\d\b|\b\d{1,2}/\d{1,2}(?:/\d+)?\b|\b\d{1,2}(?:st|nd|rd|th)\b",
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
        isinstance(r, dict) and all(isinstance(r.get(k), str) for k in ("id", "who", "text", "due", "added", "uid"))
        for r in rows
    ):
        raise ValueError("to-do file has the wrong shape")
    return rows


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
    return set(re.findall(r"[^\W\d_]{2,}|\d+", _WHEN.sub(" ", text.lower()))) - _SMALL


def _same(row: dict[str, Any], who: str, text: str, due: date | None, today: date) -> bool:
    """Whether a fact worded anew today is one that was on the list before."""
    if row["who"] != who:
        return False
    old_due, a, b = _day(row.get("due")), _words(row["text"]), _words(text)
    numbers = [{w for w in words if w.isdigit()} for words in (a, b)]
    if all(numbers) and not numbers[0] & numbers[1]:
        return False                                    # chapter 3 is not chapter 4
    shared = len(a & b) / min(len(a), len(b)) if a and b else float(row["text"].lower() == text.lower())
    if old_due and due:
        return old_due == due and shared > 0.5
    return shared >= 0.6 and today - (_day(row.get("added")) or today) <= timedelta(days=7)


def _read(item: Any) -> tuple[str, str, date | None] | None:
    """(who, text, due) of a fact that asks for something, or None."""
    if not isinstance(item, dict) or item.get("to_do") is not True:
        return None
    about, text = item.get("about"), item.get("text")
    if not (isinstance(about, list) and len(about) == 1 and isinstance(text, str)):
        return None
    text = " ".join(untrusted.canonicalize(text)[0].split())
    if not 0 < len(text) <= 200 or untrusted.scan(text) or untrusted.has_link(text):
        return None
    return str(about[0]), text, _day(item.get("due"))


def _title(row: dict[str, Any], tmap: scrub.TokenMap) -> str:
    text = row["text"] if row["who"] == "[[FAMILY]]" else f"{row['who']}: {row['text']}"
    return scrub.rehydrate(text, tmap)


def _with_state(rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Each row with what the list says now: open, done, or gone (someone
    deleted it, which also means that it needs no more attention)."""
    by_uid = {i.get("uid"): i.get("status") for i in ha.get_todo_items(config.TODO_ENTITY)}
    names = {"needs_action": "open", "completed": "done"}
    # A row without a uid was added but not found again: assume that it is open.
    return [(r, names.get(by_uid.get(r["uid"]), "gone") if r["uid"] else "open") for r in rows]


def add_new(items: Any, tmap: scrub.TokenMap, today: date) -> int:
    """Put today's new things to do on the list. Returns how many."""
    rows, added = _load(), 0
    rows = [r for r in rows if today - (_day(r.get("added")) or today) <= timedelta(days=60)]
    for item in items if isinstance(items, list) else []:
        found = _read(item)
        if found is None or found[0] not in tmap.tokens():
            continue
        who, text, due = found
        if (due and due < today) or any(_same(r, who, text, due, today) for r in rows):
            continue
        row = {"id": uuid.uuid4().hex[:12], "who": who, "text": text,
               "due": due.isoformat() if due else "", "added": today.isoformat()}
        title, before = _title(row, tmap), {i.get("uid") for i in ha.get_todo_items(config.TODO_ENTITY)}
        ha.call_service("todo", "add_item", {
            "entity_id": config.TODO_ENTITY, "item": title, **({"due_date": row["due"]} if due else {})})
        row["uid"] = next((i["uid"] for i in ha.get_todo_items(config.TODO_ENTITY)
                           if i.get("uid") not in before and i.get("summary") == title), "")
        rows.append(row)
        _save(rows)                                     # after each, so a crash repeats at most one
        added += 1
    return added


def buttons(tmap: scrub.TokenMap, today: date) -> list[dict[str, str]]:
    """A Done button for what is due soonest. A phone shows three at most."""
    near = [
        (r["due"], r) for r, state in _with_state(_load())
        if state == "open" and r["uid"] and (due := _day(r["due"])) and today <= due <= today + timedelta(days=1)
    ]
    near.sort(key=lambda pair: pair[0])
    return [{"action": f"{DONE}{r['id']}", "title": f"Done: {_title(r, tmap)}"[:60]} for _, r in near[:3]]


def without_done(items: Any, today: date) -> Any:
    """Today's facts, less those that somebody has already dealt with."""
    if not isinstance(items, list):
        return items
    over = [r for r, state in _with_state(_load()) if state != "open"]
    return [
        i for i in items
        if (found := _read(i)) is None or not any(_same(r, *found, today) for r in over)
    ]


def for_cloud(today: date) -> dict[str, list[dict[str, str]]]:
    """What the planner may know: only what it wrote itself, in tokens, and
    whether it is done. Nothing that a person typed on the list ever leaves."""
    out: dict[str, list[dict[str, str]]] = {"open": [], "done": []}
    for row, state in _with_state(_load()):
        last = max(_day(row["due"]) or date.min, _day(row["added"]) or date.min)
        if today - last <= timedelta(days=7):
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
    ha.call_service("todo", "update_item", {
        "entity_id": config.TODO_ENTITY, "item": row["uid"],
        "status": "completed" if prefix == DONE else "needs_action"})
    if prefix == UNDO:
        return {"title": "hearthbeat · back on the list", "message": title}
    return {"title": "hearthbeat · done", "message": title,
            "data": {"actions": [{"action": f"{UNDO}{row['id']}", "title": "Undo"}]}}
