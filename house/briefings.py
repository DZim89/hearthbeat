"""Each family member's own morning briefing, decided inside the house.

The cloud writes one list of facts, each tagged with who it is about and what
kind of fact it is. Pure code here picks what one person may see. No model
decides that. Roles and ages live in config/members.local.yaml, which stays on the
house machine. The cloud sees only tokens, though one like [[P_KID1]] says a lot.

Default-deny. A fact reaches a child only if every check passes; anything else
stays in the full briefing that the adults get. See docs/BRIEFINGS.md.
"""

from __future__ import annotations

import re
import unicodedata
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
MAX_MESSAGE = 600

# Ordinary school phrases that hold a word from one of the lists below.
_HARMLESS = re.compile(
    r"\b(?:parents?(?:[ /]*(?:or|/)[ /]*guardians?)?(?:'s)? (?:signatures?|initials|teacher|night)"
    r"|(?:signed by|signature from|have|ask|get) (?:a|your|one) (?:parent(?: or guardian)?|guardian)(?: to)?"
    r"(?= sign| by| before| and|[.,!]|$)"
    r"|parent-teacher|(?:mother|father)['\u2019]?s['\u2019]? day|twin day|(?:daddy|father|mother|mommy)[- ](?:daughter|son)"
    r"|extra credit|(?:pay(?:ing)?|paid) (?:close |extra )?attention|bill of rights|(?:worksheet|unit|quiz|test) on money)",
    re.IGNORECASE,
)
_MONEY = re.compile(
    r"[$€£¥¢]|\b(?:dollars?|bucks?|cents|euros?|usd|money|cash|pay(?:s|ing|ments?|able|day|check)?|paid"
    r"|unpaid|fees?|costs?|pric(?:e|es|ed|ing)|owe[sd]?|owing|bills?|invoices?|refunds?|budgets?|tuition|rent"
    r"|mortgages?|debts?|venmo|paypal|zelle|debit|credit cards?|bank accounts?|salary|income|taxes"
    r"|overdue balance|(?:account|lunch) balance|balance (?:is|due|owed)|overdrawn|deposits?)\b",
    re.IGNORECASE,
)
# Adult matters that give themselves away even when the topic looks harmless.
_ADULT = re.compile(
    r"\b(?:divorces?|custody|mediation|lawyers?|attorneys?|court (?:hearing|date|case)|in court|to court"
    r"|surger(?:y|ies)|hospitals?|chemo\w*|biops(?:y|ies)|diagnos\w+|laid off|layoffs?|got fired"
    r"|work (?:conflict|trip|meeting)|work(?:s|ing)? late)\b",
    re.IGNORECASE,
)
# People who are described instead of named. Grandparents are left to the token
# map, because a policy may allow a child to hear about them.
_RELATIVES = re.compile(
    r"\b(?:(?:step|half)[- ]?)?(?:brothers?|sisters?|siblings?|bro|sis|twins?|mothers?|fathers?|mommy|daddy"
    r"|mom(?:ma)?s?|mum(?:my)?s?|mamas?|dads?|papas?|parents?|husband|wife|spouse|sons?|daughters?|aunt(?:ie)?s?"
    r"|uncles?|cousins?|nephews?|nieces?)\b",
    re.IGNORECASE,
)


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


def _names_someone_else(text: str, allowed: set[str], tmap: scrub.TokenMap) -> bool:
    """Whether the text points at anyone but the people allowed, by token, by
    name, by a sloppy spelling of either ("p_kid2", "Sams", "Jórdan"), or by
    a word like "brother". Rooms are not people."""
    bare = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    for spelling in {text, bare, re.sub(r"(?<=\w)s\b", "", bare)}:
        named = scrub.apply_map(spelling, tmap)[0]
        found = {t for t in scrub.TOKEN_RE.findall(named) if not t.startswith("[[R_")}
        rest = scrub.TOKEN_RE.sub(" ", named)
        for token in tmap.tokens():
            loose = r"[\W_]*".join(map(re.escape, token.strip("[]").split("_")))
            if "_" in token and re.search(rf"(?<![^\W_]){loose}(?![^\W_])", rest, re.IGNORECASE):
                found.add(token)
        if not found <= allowed or _RELATIVES.search(_HARMLESS.sub(" ", rest)):
            return True
    return False


def is_private_matter(text: str) -> bool:
    """Money, or something adults would want to word themselves."""
    text = _HARMLESS.sub(" ", _plain(text))
    return bool(_MONEY.search(text) or _ADULT.search(text))


def why_not(item: Any, person: str, rule: dict[str, Any], tmap: scrub.TokenMap) -> str | None:
    """None if this person may see this fact, else the name of the first check it
    fails. The name says nothing about the fact, so it is safe to log."""
    if not isinstance(item, dict):
        return "malformed"
    about, text = item.get("about"), item.get("text")
    if not (isinstance(about, list) and about and isinstance(text, str) and 0 < len(text.strip()) <= MAX_TEXT):
        return "malformed"
    topics = rule.get("topics")
    if not isinstance(topics, list) or item.get("topic") not in topics:
        return "topic"
    if not {str(a) for a in about} <= {person, FAMILY}:
        return "about_someone_else"
    text = _plain(text)
    if untrusted.scan(text) or untrusted.has_link(text):
        return "unsafe_text"
    if _names_someone_else(text, {person, FAMILY, *(rule.get("may_mention") or [])}, tmap):
        return "names_someone_else"
    if _MONEY.search(_HARMLESS.sub(" ", text)):
        return "money"
    return "adult_matter" if _ADULT.search(text) else None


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
    return seen, left_out


def _message(member: Member, action: dict, items: Any, rule: dict, tmap: scrub.TokenMap):
    hello, left_out = f"Good morning {member.token}!", Counter()
    if rule.get("sees") == "everything":        # written to the lead, so say so
        body = str(action.get("message", "")).strip()
        text = f"{hello} Today's briefing for {action.get('entity')}:\n{body}" if body else ""
        return scrub.rehydrate(text, tmap)[:MAX_MESSAGE], left_out
    facts, left_out = build(member.token, items, rule, tmap)
    text = scrub.rehydrate(hello, tmap)
    limit = int(rule.get("max_items", 6))
    for n, fact in enumerate(facts):            # whole facts only, and say if some did not fit
        line = f"\n• {scrub.rehydrate(fact, tmap)}"
        if n == limit or len(text + line) > MAX_MESSAGE - 40:
            left_out["no_room"] = len(facts) - n
            text += f"\n+{len(facts) - n} more. Ask a grown-up."
            break
        text += line
    return text if facts else "", left_out      # nothing to say, so say nothing


def is_todays(run_id: str, today: date) -> bool:
    """A run is named after its day. One that waited in the queue overnight says
    "today" and means yesterday. Hand-named test runs count as today's."""
    try:
        return date.fromisoformat(run_id[:10]) == today
    except ValueError:
        return True


def deliver(doc: dict[str, Any], policy: Policy, tmap: scrub.TokenMap) -> None:
    """After the household lead has the full briefing. Never raises, and one
    phone that cannot be reached does not cost the others theirs."""
    action, now, totals = doc.get("action") or {}, datetime.now(policy.tz), Counter()
    try:
        if not is_todays(str(doc.get("run_id", "")), now.date()):
            print("[briefings] an older day's briefing, so only the lead got it")
            return
        roles = policy.raw["member_briefings"]["roles"]
        members = load_members(roles, tmap, now.date())
    except Exception as e:  # noqa: BLE001
        print(f"[briefings] nobody but the lead was briefed: {type(e).__name__}")
        return
    for member in members:
        if member.token == action.get("entity"):
            continue                                    # the lead already has it
        try:
            message, left_out = _message(member, action, doc.get("items"), roles[member.role], tmap)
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
                ha.call_service("notify", member.notify_service,
                                {"title": "hearthbeat · your morning", "message": message})
                outcome = "sent"
            print(f"[briefings] {member.token}: {outcome}, left out {dict(left_out)}")
        except Exception as e:  # noqa: BLE001
            outcome = "failed"
            print(f"[briefings] {member.token}: failed, {type(e).__name__}")
        totals[outcome] += 1
    if totals:
        # Events can leave the house, so totals only: who is a child stays here.
        events.emit("family_briefed", **totals)
