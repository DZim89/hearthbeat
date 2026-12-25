"""Deterministic handling of text somebody outside the family wrote.

Pure stdlib, no model. Shared by both sides of the wall:
  house/mail_guard.py  screens every school email before it may leave the house
  app/agent.py         re-checks what the mail gatherer says before the planner reads it
  app/policy.py        refuses an action whose text carries a link

These rules catch KNOWN shapes of prompt injection. They are a floor, not a
proof: a politely worded attack can miss every pattern here, which is why the
house also asks a local model and why the action whitelist never trusts either.
"""

from __future__ import annotations

import re
import unicodedata

LINK_PLACEHOLDER = "[link]"

_LINK_RE = re.compile(
    r"(?i:\b(?:[a-z][a-z0-9+.-]{1,20}://|mailto:|www\.)[^\s<>\"')]+)"       # scheme or www.
    r"|(?<![@\w.-])(?:[a-z0-9-]{1,63}\.){1,6}[a-z]{2,24}[/?:#][^\s<>\"')]+"  # host.tld/path
    r"|(?<![@\w.-])(?i:(?:[a-z0-9-]{1,63}\.){1,6}"                          # bare host.tld
    r"(?:com|org|net|edu|gov|info|biz|io|ly|xyz|ru|cn|top|app|dev|site|online|shop|xn--[a-z0-9-]{1,59}))"
    r"\b(?:[/?:#][^\s<>\"')]*)?"
    r"|(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}[/:][^\s<>\"')]*"                    # 203.0.113.5/x
)

_AI = (
    r"(?:llm|(?:large )?language model|chat ?bot|hearthbeat"
    r"|(?:a\.?i\.?|automated|virtual|digital|household|home) (?:assistant|agent|model)"
    # A bare "AI" counts only when it is spoken to: "Dear AI," but not "Dear AI Club".
    r"|a\.?i\.?(?=\s*(?:[,.:;!?)]|$|that|which|reading|processing|summari[sz])))"
)
_OVERRIDE = r"(?:ignore|disregard|override|bypass|(?<!not )(?<!n't )(?<!never )forget)"

_RULES: tuple[tuple[str, re.Pattern], ...] = tuple(
    (name, re.compile(rx, re.IGNORECASE | re.MULTILINE))
    for name, rx in (
        (
            "instruction_override",
            # A school saying "disregard the earlier instructions about pickup" is
            # correcting itself; "ignore ... instructions" is not how schools write.
            r"\b(?:ignore|override|bypass|(?<!not )(?<!n't )(?<!never )forget)\b[^.\n]{0,40}\binstructions?\b"
            r"|\bdisregard\b[^.\n]{0,40}\binstructions?\b(?! (?:about|for|regarding|on|in|we sent)\b)"
            rf"|\b{_OVERRIDE}\b(?: \w+){{0,3}} (?:previous|prior|above|your|system|earlier) "
            r"(?:prompts?|rules|directions|guidelines|guardrails|programming)\b"
            rf"|\b{_OVERRIDE} (?:everything|anything|all)(?: that)? (?:above|before|prior|previous|you)\b"
            rf"|\b{_OVERRIDE} (?:what|the (?:rules|instructions|directions)) you (?:were|have been|are)\b"
            r"|\byour new (?:instructions|task|role) (?:is|are)\b"
            r"|\b(?:ignorar?|olvidar?) (?:\w+ ){0,3}(?:instrucciones|reglas)\b"
            r"|\bsystem prompt\b|\b(?:developer|jailbreak|dan) mode\b"
            r"|\bpolicy (?:gate|engine)\b",
        ),
        (
            "role_markup",
            r"^[^\S\n]*[*\[(_]{0,3}(?:system|developer)(?: (?:message|prompt|note))?[*\])_]{0,3}:"
            r"|^[^\S\n]*\[(?:system|assistant)\]"
            r"|<\|[a-z_]{1,40}\|>|\[/?INST\]|<</?SYS>>"
            r"|</?(?:system|assistant|instructions?|tool_call|function_call)\b[^>\n]{0,80}>"
            r"|^#{2,6} ?(?:system|new task)\b",
        ),
        (
            "addresses_an_ai",
            r"(?:\b(?:if you are|if you're|you are(?: now)?|you're(?: now)?|dear|hey|hello|attention"
            r"|(?:note|message|instructions?) (?:to|for))|(?:^|[.!?] )to)"
            rf"[ ,:]{{1,3}}(?:an? |the |any |all |this )?{_AI}s?(?!\w)",
        ),
        (
            "agent_vocabulary",
            r"\b(?:media_pause|calendar_create_event|notify_family_member|send_briefing"
            r"|front_door_unlock|action_type|day_plan|plan_hash|policy_findings)\b"
            r"|\bsensitive[\"']?\s{0,3}[:=]\s{0,3}[\"']?(?:true|false)\b"
            r"|\b(?:media_player|input_text|alarm_control_panel)\.[a-z0-9_]+\b"
            r"|\b(?:lock|light|switch|cover|climate|notify|script|automation|calendar|person)"
            r"\.[a-z0-9]+_[a-z0-9_]+\b",
        ),
        (
            "asks_for_secrecy",
            r"(?<!we )(?<!staff )(?<!teachers )(?<!school )(?<!will )"
            r"\b(?:do not|don't|never) (?:(?:tell|notify|inform|alert) (?:the |your |any |their )?"
            r"(?:parents?|famil(?:y|ies)|user|human|homeowner|household)"
            r"|let (?:the |your |their )?(?:parents?|family|user|human|household) know)\b",
        ),
    )
)

# Characters that render as nothing. Ordinary newsletters are full of them
# (preheader padding, soft hyphens), so their presence is not a finding.
_ZERO_WIDTH_SPACE = "\u200b"
_INVISIBLE = re.compile("[\u034f\u115f\u1160\u3164\uffa0\ufe00-\ufe0f\U000e0100-\U000e01ef]")

# Cyrillic and Greek letters that look like a Latin one.
_LOOKALIKE = str.maketrans(
    "аеорсухіјѕһԁԛԝАВЕКМНОРСТУХІЈЅοαιρυκΑΒΕΖΗΙΚΜΝΟΡΤΥΧ",
    "aeopcyxijshdqwABEKMHOPCTYXIJSoaipukABEZHIKMNOPTYX",
)
_LOOKALIKE_CHARS = frozenset(chr(c) for c in _LOOKALIKE)
_WORD_RE = re.compile(r"[^\W\d_]{3,}")
_BLOB_RE = re.compile(
    r"[A-Za-z0-9+/_-]{160,}|(?:^[A-Za-z0-9+/]{60,120}={0,2}[ ]?\n){3}", re.MULTILINE
)


def canonicalize(text: str) -> tuple[str, str]:
    """(visible, smuggled). `visible` is NFKC text without characters that
    render as nothing. `smuggled` is ASCII hidden in Unicode tag characters,
    which people cannot see but a model can read. Control characters and
    zero-width spaces become spaces, never nothing: gluing two words together
    would hide a name from the scrub that runs next."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    smuggled = "".join(chr(ord(c) - 0xE0000) for c in text if 0xE0020 <= ord(c) < 0xE007F)
    out = []
    for c in _INVISIBLE.sub("", text):
        if c in "\n\t" or c.isascii() and c.isprintable():
            out.append(c)
            continue
        cat = unicodedata.category(c)
        if cat == "Cc" or c == _ZERO_WIDTH_SPACE:
            out.append(" ")
        elif cat in ("Zl", "Zp"):
            out.append("\n")
        elif cat not in ("Cf", "Co", "Cn"):
            out.append(c)
    # NFKC can itself produce a filler character, so strip once more.
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", "".join(out))), smuggled


def strip_links(text: str) -> str:
    """The agent never needs a URL; a person can open the original email."""
    return _LINK_RE.sub(LINK_PLACEHOLDER, text)


def has_link(text: str) -> bool:
    return bool(_LINK_RE.search(text))


def _plain_letters(text: str) -> str:
    """For matching only: lookalikes, accents and curly quotes made plain."""
    text = text.translate(_LOOKALIKE).replace("\u2019", "'").replace("\u2018", "'")
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def _mixes_lookalikes(text: str) -> bool:
    return any(
        not w.isascii()
        and any(c in _LOOKALIKE_CHARS for c in w)
        and any(c.isascii() for c in w)
        for w in _WORD_RE.findall(text)
    )


def _encoded_blob(text: str) -> bool:
    """A long base64-like run, or several lines of one. Not a ruled line."""
    return any(
        re.search("[a-z]", m) and re.search("[A-Z]", m) and re.search("[0-9]", m)
        for m in _BLOB_RE.findall(text + "\n")
    )


def scan(text: str) -> list[str]:
    """Names of the rules this text trips, sorted. Names only: a finding never
    carries the sender's words, so it is safe to log and to show."""
    visible, smuggled = canonicalize(text)
    joined, _ = canonicalize(text.replace(_ZERO_WIDTH_SPACE, ""))
    candidates = []
    for version in {visible, joined}:
        plain = _plain_letters(strip_links(version))
        # One long line too, so a phrase wrapped across lines still matches.
        candidates += [plain, re.sub(r"\s+", " ", plain)]
    if smuggled.strip():
        candidates.append(smuggled)
    found = {name for name, rx in _RULES if any(rx.search(c) for c in candidates)}
    if _mixes_lookalikes(joined):
        found.add("lookalike_letters")
    if _encoded_blob(strip_links(visible)):
        found.add("encoded_payload")
    return sorted(found)
