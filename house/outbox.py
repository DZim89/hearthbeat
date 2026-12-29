"""What this house already did, kept in a file at home.

The cloud is told after something was sent. If the connection drops in between, the
cloud still says "to do", and only this file knows that it went out. It also holds what
was shown to the lead before an approval, when to try again, and what the lead still
has to be told. Raises Broken if it does not work: then nothing goes out, rather than twice.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from house import config
from house.lock import locked

SENDING, SENT, UNSURE, WAITING, GAVE_UP = "sending", "sent", "unsure", "waiting", "gave_up"
# After a clear refusal, like Home Assistant restarting. About an hour in all.
WAITS_S = (30, 60, 120, 240, 480, 900, 900, 900)
# After no answer, a question or a note may have arrived. So a few times, far apart.
NO_ANSWER_WAIT, NO_ANSWER_TRIES = timedelta(minutes=10), 3
KEEP_DAYS = 14      # older approvals are refused for their age, and `until` keeps the others longer


class Broken(RuntimeError):
    """The file cannot be read or written."""


def _load() -> dict[str, Any]:
    try:
        data = json.loads(config.OUTBOX_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"actions": {}, "notes": []}
    except (OSError, ValueError) as e:
        raise Broken(type(e).__name__) from e
    if not (
        isinstance(data, dict) and isinstance(data.get("actions"), dict) and isinstance(data.get("notes"), list)
        and all(isinstance(row, dict) for row in data["actions"].values())
        and all(isinstance(note, dict) and isinstance(note.get("text"), str) for note in data["notes"])
    ):
        raise Broken("wrong shape")
    return data


@contextmanager
def _open() -> Iterator[dict[str, Any]]:
    """Read, change and save as one step. It is on the disk before this returns."""
    try:
        with locked(config.OUTBOX_PATH.with_suffix(".lock")):
            data = _load()
            yield data
            tmp = config.OUTBOX_PATH.with_suffix(".tmp")
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, config.OUTBOX_PATH)
    except OSError as e:
        raise Broken(type(e).__name__) from e


def _row(action_id: str) -> dict[str, Any]:
    return _load()["actions"].get(action_id) or {}


def _set(action_id: str, now: datetime, note: str = "", **change: Any) -> None:
    with _open() as data:
        oldest = (now - timedelta(days=KEEP_DAYS)).timestamp()
        data["actions"] = {k: r for k, r in data["actions"].items() if max(r.get("at", 0), r.get("until", 0)) >= oldest}
        data["actions"].setdefault(action_id, {}).update(change, at=now.timestamp())
        _add(data, note)


def state(action_id: str) -> str:
    return str(_row(action_id).get("state", ""))


def starting(action_id: str, now: datetime, until: datetime | None = None) -> None:
    """`until`: an action with its own time can still come back then, so it is remembered for that long."""
    _set(action_id, now, state=SENDING, **({"until": until.timestamp()} if until else {}))


def sent(action_id: str, now: datetime, note: str = "") -> None:
    _set(action_id, now, note, state=SENT)


def unsure(action_id: str, now: datetime, note: str) -> None:
    """It may have gone out, so it is not done again."""
    _set(action_id, now, note, state=UNSURE)


def gave_up(action_id: str, now: datetime, note: str) -> None:
    _set(action_id, now, note, state=GAVE_UP)


def not_sent(action_id: str, now: datetime) -> bool:
    """It surely did not go out. Returns whether it is tried again."""
    tries = int(_row(action_id).get("tries", 0))
    if tries >= len(WAITS_S):
        return False
    _set(action_id, now, state=WAITING, tries=tries + 1, not_before=now.timestamp() + WAITS_S[tries])
    return True


def ready(action_id: str, now: datetime) -> bool:
    row = _row(action_id)
    return row.get("state") != WAITING or now.timestamp() >= row.get("not_before", 0)


def family_next(action_id: str, now: datetime) -> bool:
    """True once: the others' briefings can start. Saved first, so that nobody gets two."""
    if _row(action_id).get("family"):
        return False
    _set(action_id, now, family=True)
    return True


# ---- what the lead was asked ------------------------------------------------

def digest(action: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(action, sort_keys=True, default=str).encode()).hexdigest()


def may_ask(action_id: str, action: dict[str, Any], now: datetime) -> bool:
    """Not again while the same question is on the phone, or may be."""
    row = _row(action_id)
    if row.get("shown") != digest(action):
        return True
    return not row.get("arrived") and row.get("asks", 0) < NO_ANSWER_TRIES and (
        now.timestamp() >= row.get("asked", 0) + NO_ANSWER_WAIT.total_seconds())


def asking(action_id: str, action: dict[str, Any], now: datetime) -> None:
    row = _row(action_id)
    asks = row.get("asks", 0) if row.get("shown") == digest(action) else 0
    _set(action_id, now, shown=digest(action), asked=now.timestamp(), asks=asks + 1, arrived=False, yes="",
         day=now.date().isoformat())


def asked(action_id: str, now: datetime, arrived: bool) -> None:
    """If it surely did not arrive, it may be asked again right away."""
    _set(action_id, now, arrived=arrived, **({} if arrived else {"asked": 0, "asks": 0}))


def arrived(action_id: str) -> bool:
    """Whether the question surely arrived. Then only the cloud still has to hear it."""
    return bool(_row(action_id).get("arrived"))


def asked_on(action_id: str) -> str:
    """The day of the last question about it. The cloud can change the day of its plan, but not this."""
    return str(_row(action_id).get("day", ""))


def was_shown(action_id: str, action: dict[str, Any]) -> bool:
    """Whether the lead saw this very action, and nothing in it changed since."""
    return _row(action_id).get("shown") == digest(action)


def yes(action_id: str, now: datetime) -> None:
    """The lead said yes to the last question about it."""
    _set(action_id, now, yes=_row(action_id).get("shown", ""))


def no_yes(action_id: str, now: datetime) -> None:
    """A No, or too late: an earlier yes counts for nothing any more."""
    if _row(action_id).get("yes"):
        _set(action_id, now, yes="")


def said_yes(action_id: str, action: dict[str, Any]) -> bool:
    return _row(action_id).get("yes") == digest(action)


def is_latest(action_id: str, seen: str) -> bool:
    """Whether a button belongs to the last question about this action."""
    return bool(seen) and str(_row(action_id).get("shown", "")).startswith(seen)


# ---- what the lead still has to hear ----------------------------------------

def _add(data: dict[str, Any], text: str) -> None:
    if text and not any(n["text"] == text for n in data["notes"]):
        data["notes"].append({"text": text, "tries": 0, "not_before": 0})


def add_note(text: str) -> None:
    """In token form, and kept until it was delivered."""
    with _open() as data:
        _add(data, text)


def notes(now: datetime | None = None) -> list[str]:
    return [n["text"] for n in _load()["notes"] if now is None or now.timestamp() >= n.get("not_before", 0)]


def told(text: str, now: datetime, arrived: bool = True) -> None:
    """Without an answer it may not have arrived, so it is said again later, but not forever."""
    with _open() as data:
        for n in data["notes"]:
            if n["text"] == text:
                n.update(tries=n.get("tries", 0) + 1, not_before=now.timestamp() + NO_ANSWER_WAIT.total_seconds())
        data["notes"] = [n for n in data["notes"]
                         if n["text"] != text or not (arrived or n["tries"] > NO_ANSWER_TRIES)]


def not_told(text: str) -> None:
    """It surely did not arrive, so that try does not count."""
    with _open() as data:
        _add(data, text)
        for n in data["notes"]:
            if n["text"] == text:
                n.update(tries=0, not_before=0)
