"""Each family member's own morning briefing, decided inside the house.

The cloud writes one list of facts, each tagged with who it is about and what
kind of fact it is. Pure code here picks what one person may see. No model
decides that, and the cloud never learns who is a child: roles live in
config/members.local.yaml, which stays on the house machine.

Default-deny. A fact reaches a child only if every check passes; anything else
stays in the full briefing that the adults get. See docs/BRIEFINGS.md.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import yaml

from app import untrusted
from app.policy import Policy
from house import config, events, ha, scrub

FAMILY = "[[FAMILY]]"
MAX_TEXT = 200

_MONEY = re.compile(
    r"[$€£¥]|\b(?:dollars?|bucks|cents|euros?|usd|money|cash|pay(?:s|ing|ments?|able|day|check)?|paid|unpaid"
    r"|fees?|costs?|pric(?:e|es|ed|ing)|owe[sd]?|owing|bills?|invoices?|refunds?|budgets?|tuition|rent"
    r"|mortgages?|loans?|debts?|donat(?:e|es|ion|ions)|fundrais\w{1,6}|venmo|paypal|zelle|credit|debit"
    r"|bank|salary|income|tax(?:es)?|balance (?:due|owed)|checks? (?:for|to|payable))\b",
    re.IGNORECASE,
)
# People who are described instead of named. Aliases like "Mom" are caught as names.
_RELATIVES = re.compile(
    r"\b(?:(?:step|half)[- ]?)?(?:brothers?|sisters?|siblings?|bro|sis|twins?|mothers?|fathers?|mommy|daddy"
    r"|parents?|husband|wife|spouse|sons?|daughters?|aunts?|uncles?|cousins?|grand(?:ma|pa|mother|father|parents?))\b",
    re.IGNORECASE,
)
_GREETING = re.compile(r"^\s*(?:good morning|morning|hi|hello)?[ ,]*\[\[[A-Z0-9_]+\]\][ .,!:]*", re.IGNORECASE)


@dataclass(frozen=True)
class Member:
    token: str
    role: str
    notify_service: str = ""
    send: bool = False


def load_members(roles: dict[str, Any], tmap: scrub.TokenMap, today: date) -> list[Member]:
    """Nobody, unless the house has a members file. A bad entry is skipped."""
    if not config.MEMBERS_PATH.exists():
        return []
    rows = (yaml.safe_load(config.MEMBERS_PATH.read_text(encoding="utf-8")) or {}).get("members")
    members = []
    for token, row in (rows or {}).items():
        try:
            role = row["role"]
            for later in sorted(row.get("later") or [], key=lambda x: x["from"]):
                if later["from"] <= today:      # for example a new role on a birthday
                    role = later["role"]
            if token not in tmap.tokens() or role not in roles:
                raise ValueError("unknown person or role")
            members.append(Member(
                token, role, str(row.get("notify_service") or ""), row.get("send") is True))
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            print(f"[briefings] skipped a member: {type(e).__name__}")
    return members


def _plain(text: str) -> str:
    return " ".join(untrusted.canonicalize(text)[0].split())


def why_not(item: Any, person: str, rule: dict[str, Any], tmap: scrub.TokenMap) -> str | None:
    """None if this person may see this fact, else the name of the first check it
    fails. The name says nothing about the fact, so it is safe to log."""
    if not isinstance(item, dict):
        return "malformed"
    about, text = item.get("about"), item.get("text")
    if not (isinstance(about, list) and about and isinstance(text, str) and 0 < len(text.strip()) <= MAX_TEXT):
        return "malformed"
    if item.get("topic") not in (rule.get("topics") or []):
        return "topic"
    if not {str(a) for a in about} <= {person, FAMILY}:
        return "about_someone_else"
    text = _plain(text)
    if untrusted.scan(text) or untrusted.has_link(text):
        return "unsafe_text"
    named = scrub.apply_map(text, tmap)[0]              # a name written out counts too
    allowed = {person, FAMILY, *(rule.get("may_mention") or [])}
    if not set(scrub.TOKEN_RE.findall(named)) <= allowed or _RELATIVES.search(named):
        return "names_someone_else"
    if _MONEY.search(named):
        return "money"
    return None


def build(person: str, items: Any, rule: dict[str, Any], tmap: scrub.TokenMap) -> tuple[list[str], Counter]:
    """(facts this person may see, how many were left out and why)."""
    seen: list[str] = []
    left_out: Counter = Counter()
    for item in items if isinstance(items, list) else []:
        reason = why_not(item, person, rule, tmap)
        if reason:
            left_out[reason] += 1
        elif _plain(item["text"]) not in seen:
            seen.append(_plain(item["text"]))
    return seen[: int(rule.get("max_items", 6))], left_out


def _message(member: Member, lead_message: str, items: Any, rule: dict, tmap: scrub.TokenMap):
    if rule.get("sees") == "everything":
        body, left_out = _GREETING.sub("", lead_message, count=1).strip(), Counter()
    else:
        facts, left_out = build(member.token, items, rule, tmap)
        body = "\n".join(f"• {fact}" for fact in facts)
    if not body:
        return "", left_out                             # nothing to say, so say nothing
    return scrub.rehydrate(f"Good morning {member.token}!\n{body}", tmap)[:600], left_out


def deliver(action: dict[str, Any], items: Any, policy: Policy, tmap: scrub.TokenMap) -> None:
    """After the household lead has the full briefing. Never raises: one phone
    that cannot be reached must not cost the others theirs."""
    roles = (policy.raw.get("member_briefings") or {}).get("roles") or {}
    now = datetime.now(policy.tz)
    try:
        members = load_members(roles, tmap, now.date())
    except (OSError, yaml.YAMLError) as e:
        print(f"[briefings] members file unusable, nobody but the lead was briefed: {type(e).__name__}")
        return
    for member in members:
        if member.token == action.get("entity"):
            continue                                    # the lead already has it
        try:
            message, left_out = _message(
                member, str(action.get("message", "")), items, roles[member.role], tmap)
            if not message:
                outcome = "nothing_to_say"
            elif not (member.send and member.notify_service):
                outcome = "preview"
                config.PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
                name = f"{now.date()}-{member.token.strip('[]')}.txt"
                (config.PREVIEW_DIR / name).write_text(message, encoding="utf-8")
            elif policy.in_quiet_hours(now):
                outcome = "quiet_hours"
            else:
                outcome = "sent"
                ha.call_service("notify", member.notify_service,
                                {"title": "hearthbeat · your morning", "message": message})
            events.emit("member_briefing", member=member.token, role=member.role,
                        outcome=outcome, left_out=dict(left_out))
            print(f"[briefings] {member.token} ({member.role}): {outcome}, left out {dict(left_out)}")
        except Exception as e:  # noqa: BLE001
            print(f"[briefings] {member.token} failed: {type(e).__name__}: {e}")
