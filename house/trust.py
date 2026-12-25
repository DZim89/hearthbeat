"""Earned trust: after enough approvals in a row, the lead may let the house send
one kind of message without asking. See docs/EARNED_TRUST.md.

Kept in a file on the house machine. The cloud can neither read nor claim it.
Anything unclear (no file, a broken file, an unknown state) means: ask.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timedelta
from typing import Any

from app import untrusted
from app.policy import Policy
from house import briefings, config, scrub

# What the lead's phone sends back. docs/ha_automation.yaml forwards HEARTH_*.
YES = "HEARTH_TRUST_"
NO = "HEARTH_KEEPASKING_"
STOP = "HEARTH_ASKAGAIN_"


def _load() -> dict[str, dict[str, Any]]:
    """Raises if the file is there but unreadable: forgetting a "no" and asking
    again would break a promise."""
    try:
        data = json.loads(config.TRUST_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("trust file has the wrong shape")
    return data


def _save(data: dict[str, dict[str, Any]]) -> None:
    config.TRUST_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.TRUST_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, config.TRUST_PATH)


def kind_of(action_type: Any, person: Any) -> str:
    """Approvals count per kind: the same action to the same person."""
    return f"{action_type} {person}"


def _id(kind: str) -> str:
    return hashlib.sha256(kind.encode()).hexdigest()[:12]


def _rules(policy: Policy) -> dict[str, Any]:
    rules = policy.raw.get("earned_trust")
    return rules if isinstance(rules, dict) else {}


def _can_earn(kind: str, policy: Policy) -> bool:
    return any(
        kind == kind_of(k.get("action_type"), k.get("entity")) for k in _rules(policy).get("may_earn") or []
    )


def _until(row: dict[str, Any]) -> date:
    return date.fromisoformat(row["until"])


def allows(action: dict[str, Any], policy: Policy, tmap: scrub.TokenMap, now: datetime) -> bool:
    """Whether the house may send this one without asking. Every doubt is a no,
    and a no only means that the lead is asked as usual."""
    kind = kind_of(action.get("action_type"), action.get("entity"))
    text = f"{action.get('title') or ''} {action.get('message') or ''}"
    if not _can_earn(kind, policy) or policy.in_quiet_hours(now):
        return False
    if untrusted.scan(text) or untrusted.has_link(text) or briefings.is_private_matter(text):
        return False
    try:
        row = _load().get(kind) or {}
        today = now.astimezone(policy.tz).date()
        return (
            row.get("state") == "trusted"
            and today < _until(row)
            and (row.get("last_sent") or "") != today.isoformat()
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def mark_sent(action: dict[str, Any], policy: Policy, now: datetime) -> None:
    """Before the send: a message that fails halfway still uses up today's one."""
    data = _load()
    data[kind_of(action["action_type"], action["entity"])]["last_sent"] = (
        now.astimezone(policy.tz).date().isoformat())
    _save(data)


def record(slip: dict[str, Any], approved: bool, policy: Policy, now: datetime) -> str | None:
    """Count a tap on the lead's phone. Returns the kind to offer trust for, the
    first time enough approvals came in a row. A denial starts the count over."""
    kind = kind_of(slip.get("action_type"), slip.get("target"))
    if not _can_earn(kind, policy):
        return None
    data = _load()
    row = data.setdefault(kind, {"state": "asking", "in_a_row": 0})
    if row["state"] == "trusted" and now.astimezone(policy.tz).date() >= _until(row):
        row.update(state="asking", in_a_row=0)      # it ran out, so it is earned anew
    row["in_a_row"] = int(row["in_a_row"]) + 1 if approved else 0
    offer = row["state"] == "asking" and row["in_a_row"] >= int(_rules(policy)["approvals_in_a_row"])
    if offer:
        row["state"] = "offered"                    # saved before it is sent: asked once at most
    _save(data)
    return kind if offer else None


def not_offered(kind: str) -> None:
    """The question never reached the phone, so it still may be asked once."""
    data = _load()
    if data[kind]["state"] == "offered":
        data[kind]["state"] = "asking"
        _save(data)


def offer_message(kind: str, policy: Policy) -> dict[str, Any]:
    rules, person = _rules(policy), kind.split(" ", 1)[1]
    return {
        "title": "hearthbeat · a question",
        "message": f"You approved {rules['approvals_in_a_row']} messages to {person} in a row. Should I send "
                   f"these without asking for the next {rules['lasts_days']} days? At most one a day, and I "
                   "tell you each time.",
        "data": {"actions": [
            {"action": f"{YES}{_id(kind)}", "title": "Yes, send them"},
            {"action": f"{NO}{_id(kind)}", "title": "No, keep asking"},
        ]},
    }


def sent_message(action: dict[str, Any]) -> dict[str, Any]:
    kind = kind_of(action["action_type"], action["entity"])
    return {
        "title": f"hearthbeat · sent to {action['entity']}",
        "message": f"Sent without asking: “{action.get('message', '')}”",
        "data": {"actions": [{"action": f"{STOP}{_id(kind)}", "title": "Ask me again"}]},
    }


def answer(tap: str, policy: Policy, now: datetime) -> str | None:
    """A tap on one of the buttons above. Returns what to say back, or None if
    the tap is not one of ours or no longer means anything."""
    prefix = next((p for p in (YES, NO, STOP) if tap.startswith(p)), None)
    if prefix is None:
        return None
    data = _load()
    kind = next((k for k in data if _id(k) == tap.removeprefix(prefix)), None)
    if kind is None:
        return None
    row, person = data[kind], kind.split(" ", 1)[1]
    if prefix == YES:
        if row["state"] == "offered" and _can_earn(kind, policy):
            until = now.astimezone(policy.tz).date() + timedelta(days=int(_rules(policy)["lasts_days"]))
            row.update(state="trusted", until=until.isoformat(), last_sent="")
        elif row["state"] != "trusted":
            return None                             # an old button cannot bring trust back
        until = _until(row)                         # a second tap changes nothing
        said = (f"OK. I'll send messages to {person} without asking until {until:%B} {until.day}. "
                "Tap “Ask me again” on any of them to stop.")
    else:
        row.update(state="declined", in_a_row=0)
        said = (f"OK. I'll keep asking before each message to {person}, and I won't suggest this "
                "again unless you tell me to.")
    _save(data)
    return said


def main(argv: list[str]) -> int:
    """`python -m house.trust` lists what is trusted. `... stop` ends all of it.
    `... ask-again` lets a kind that was declined be offered once more."""
    data = _load()
    if argv == ["stop"]:
        for row in data.values():
            if row.get("state") in ("trusted", "offered"):
                row.update(state="declined", in_a_row=0)
        _save(data)
    elif argv == ["ask-again"]:
        for row in data.values():
            if row.get("state") in ("declined", "offered"):
                row.update(state="asking", in_a_row=0)
        _save(data)
    elif argv:
        print(main.__doc__)
        return 2
    for kind, row in data.items():
        print(f"{kind}: {row.get('state')}" + (f" until {row['until']}" if row.get("state") == "trusted" else ""))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
