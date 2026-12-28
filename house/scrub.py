"""Deterministic token-map scrubbing — pure stdlib, zero LLM dependencies.

This module is the privacy floor of hearthbeat. It is applied BEFORE and AFTER
the local-model (Gemma) PII pass, so the guarantee never rests on a model:

    raw text -> apply_map -> [local Gemma span detection] -> redact_spans
             -> apply_map (again) -> assert_clean -> cloud

The REAL token map (config/token_map.local.json) exists only on the house
machine and is gitignored. The repo ships a fixture map with invented names
(fixtures/token_map.fixture.json) so judge mode exercises identical code.

Rehydration (token -> real value) happens exclusively inside the house, in
house/action_poller.py. The map itself is never uploaded — the cloud holds
the configured alias set as salted hashes (see salted_alias_hashes), which the
egress guard compares against instrumented outbound request text.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

TOKEN_RE = re.compile(r"\[\[[A-Z0-9_]+\]\]")
REDACTED_RE = re.compile(r"\[\[REDACTED_\d+\]\]")

# Person aliases of this length or more are ALSO scrubbed as bare substrings
# (no word boundary): entity ids and identifiers glue names to suffixes
# ('rileys_phone', 'person.rileyh') and a boundary regex sails right past
# them. Over-firing inside a rare English word is the safe direction.
SUBSTRING_MIN_LEN = 5


class ScrubLeakError(RuntimeError):
    """Raised when text that must be clean still contains a mapped alias."""


@dataclass
class MapEntry:
    token: str                      # e.g. "[[P_KID1]]"
    kind: str                       # person | room | place | other
    aliases: list[str]              # names/spellings to tokenize before egress
    entity_ids: dict[str, str] = field(default_factory=dict)  # real HA id -> pseudonym id


@dataclass
class TokenMap:
    version: int
    salt: str
    entries: list[MapEntry]

    def aliases(self) -> list[tuple[str, str]]:
        """(alias, token) pairs, longest alias first so 'Pat Miller' wins over 'Pat'."""
        pairs = [(a, e.token) for e in self.entries for a in e.aliases if a.strip()]
        return sorted(pairs, key=lambda p: len(p[0]), reverse=True)

    def entity_pairs(self) -> list[tuple[str, str]]:
        pairs = [(real, pseudo) for e in self.entries for real, pseudo in e.entity_ids.items()]
        return sorted(pairs, key=lambda p: len(p[0]), reverse=True)

    def substring_aliases(self) -> list[tuple[str, str]]:
        """(alias, token) pairs scrubbed WITHOUT word boundaries: person names
        long enough to be identifying inside identifiers, and names of several
        words, which a missing space can glue to the next one."""
        pairs = [
            (a, e.token)
            for e in self.entries
            if e.kind in ("person", "place")
            for a in e.aliases
            if len(a) >= SUBSTRING_MIN_LEN and (e.kind == "person" or " " in a)
        ]
        return sorted(pairs, key=lambda p: len(p[0]), reverse=True)

    def short_names(self) -> list[tuple[str, str]]:
        """(alias, token) pairs of people whose name is too short to look for inside other words."""
        return [(a, t) for a, t in self.aliases()
                if 2 <= len(a) < SUBSTRING_MIN_LEN and unicodedata.normalize("NFC", a).isalpha() and any(
                    e.token == t and e.kind == "person" for e in self.entries)]

    def tokens(self) -> frozenset[str]:
        return frozenset(e.token for e in self.entries)


_APOSTROPHES = ("'", "\u2019", "\u2018", "\u02bc", "\u00b4", "`", " \u0301")   # the last: NFKC of \u00b4


def _spellings(alias: str) -> list[str]:
    """The alias as written, then the other ways the same name can be encoded:
    composed or decomposed accents, and any kind of apostrophe."""
    marks = "|".join(map(re.escape, _APOSTROPHES))
    out = [alias]
    for form in ("NFC", "NFD", "NFKC"):
        for mark in _APOSTROPHES:
            out.append(re.sub(marks, mark, unicodedata.normalize(form, alias)))
    return list(dict.fromkeys(out))


def load_map(path: str | Path) -> TokenMap:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = [
        MapEntry(
            token=e["token"],
            kind=e.get("kind", "other"),
            aliases=[s for a in e.get("aliases", []) for s in _spellings(a)],
            entity_ids=dict(e.get("entity_ids", {})),
        )
        for e in data["entries"]
    ]
    tmap = TokenMap(version=int(data["version"]), salt=data["salt"], entries=entries)
    for entry in entries:
        if not TOKEN_RE.fullmatch(entry.token):
            raise ValueError(f"map token {entry.token!r} must look like [[NAME]]")
        for alias in entry.aliases:
            if TOKEN_RE.search(alias):
                raise ValueError(f"alias {alias!r} may not contain a token")
    return tmap


def load_map_for_upload(path: str | Path) -> TokenMap:
    """The same, for everything that sends to the cloud: the wrong list lets every real name through."""
    from house import config
    tmap = load_map(path)
    if not config.MADE_UP_FAMILY:
        example = load_map(config.REPO_ROOT / "fixtures" / "token_map.fixture.json")
        people, made_up = ({a.strip().casefold() for e in m.entries if e.kind == "person" for a in e.aliases} - {""}
                           for m in (tmap, example))
        if not people:
            raise ScrubLeakError("the name list has no people on it, so nothing is uploaded")
        if people <= made_up:
            raise ScrubLeakError("the name list is the made-up family's, so nothing is uploaded")
        if tmap.salt == example.salt:   # names could be guessed from the hashes in the cloud
            raise ScrubLeakError("the name list still has the example's salt, which is public, so nothing is uploaded")
    return tmap


def _spelled(alias: str, gap: str) -> str:
    """Pattern for an alias. With a gap marker, the marker may sit between any
    two letters, and whitespace or markers may stand for a space."""
    if not gap:
        return re.escape(alias)
    g = re.escape(gap)
    return rf"[\s{g}]+".join(f"{g}*".join(map(re.escape, word)) for word in alias.split())


def _alias_regex(alias: str, gap: str = "") -> re.Pattern:
    # Word-boundary, case-insensitive. Handles multi-word aliases and possessives
    # ("Riley's" still matches the alias "Riley").
    return re.compile(
        rf"(?<![A-Za-z0-9]){_spelled(alias, gap)}(?![A-Za-z0-9])", re.IGNORECASE
    )


# What a short name with one letter more can also be: "Ha" and "has", "Tim" and "time".
_NOT_A_NAME = frozenset(
    "as does has is its less miss pass plus this thus us was yes arts kits "
    "alexa all auto bath beam bean bear beat bend bent call calm card care cars cart done even ever find fine gate "
    "gust half hall jobs join lamp land lane last lead leaf leak left lens list live lock logs loud mail main mark "
    "math mode need nest path plan play pool port rain robe robo roof room salt same star start tank time tone tune "
    "vane wall wash west wind wine wing".split())
# "media_player.sams_tv" or "sams_tv", but not a key of our own snapshot, like "friendly_name":
_ID = re.compile(r"(?<![A-Za-z0-9_.])(?:[A-Za-z0-9_]+\.)?[A-Za-z0-9_]+(?![A-Za-z0-9_.]|\"\s*:)"
                 r"|(?<![A-Za-z0-9_.])[A-Za-z0-9_]+\.[A-Za-z0-9_]+")


def _one_letter_more(alias: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}[a-z](?:\d[a-z0-9]*)?(?![A-Za-z0-9])", re.IGNORECASE)


def _short_names(text: str, tmap: TokenMap, gap: str = "") -> tuple[str, int]:
    """Short names with something glued on: "Sams", "sam2", "sam15pro", "SamsHomePod", and in
    an id also with one letter more, like "person.samh". A longer tail of letters is left,
    because "Sam" would then take "Samsung" too, and so are common words."""
    hits, g = 0, f"{re.escape(gap)}*" if gap else ""
    for alias, token in tmap.short_names():
        title = alias[:1].upper() + alias[1:].lower()
        plain = re.compile(rf"(?<![A-Za-z0-9]){_spelled(alias, gap)}{g}(?:s?\d[A-Za-z0-9]*|s(?![A-Za-z0-9]))", re.IGNORECASE)
        camel = re.compile(rf"(?:{_spelled(title, gap)}|(?<![A-Za-z0-9]){_spelled(alias.lower(), gap)}(?={g}s?[A-Z]))"
                           rf"(?:{g}s)?(?![a-z\u00df-\u00ff])")
        in_id = _one_letter_more(alias)

        def put(m: re.Match) -> str:
            nonlocal hits
            if m.group(0).lower() in _NOT_A_NAME:
                return m.group(0)
            hits += 1
            return token  # noqa: B023 (used at once)

        def each_id(m: re.Match) -> str:
            domain, dot, name = m.group(0).rpartition(".")
            return domain + dot + in_id.sub(put, name) if dot or "_" in name else m.group(0)  # noqa: B023

        for change in (lambda t: plain.sub(put, t), lambda t: camel.sub(put, t),  # noqa: B023
                       lambda t: _ID.sub(each_id, t)):
            text = _outside_tokens(text, change)
    return text, hits


def scrub_label(text: str, tmap: TokenMap) -> str:
    """The name of a device or a person in Home Assistant. It often repeats the id,
    so here a short name may have one letter more as well ("Samh")."""
    text = apply_map(text, tmap)[0]
    for alias, token in tmap.short_names():
        rx = _one_letter_more(alias)
        text = _outside_tokens(text, lambda t: rx.sub(  # noqa: B023
            lambda m: m.group(0) if m.group(0).lower() in _NOT_A_NAME else token, t))  # noqa: B023
    return text


def cut(text: str, limit: int) -> str:
    """At most `limit` letters, and never half a token."""
    for m in TOKEN_RE.finditer(text):
        if m.start() < limit < m.end():
            limit = m.start()
    return text[:limit]


def _outside_tokens(text: str, transform) -> str:
    """Apply transform only to the segments of text that are not [[TOKEN]]s —
    an alias like 'Dad' must never match inside its own token [[P_DAD]]."""
    parts: list[str] = []
    last = 0
    for m in TOKEN_RE.finditer(text):
        parts.append(transform(text[last : m.start()]))
        parts.append(m.group(0))
        last = m.end()
    parts.append(transform(text[last:]))
    return "".join(parts)


def apply_map(text: str, tmap: TokenMap, gap: str = "") -> tuple[str, int]:
    """Replace every alias/entity-id with its token. Idempotent. Returns (text, hits).

    `gap` is a marker the caller left where words may or may not be separate
    (see house/mail_guard.py); a name is found on either reading."""
    hits = 0
    for _ in range(5):      # a name that was taken out can leave the next one standing alone: "SamJo"
        text, more = _apply_once(text, tmap, gap)
        hits += more
        if not more:
            break
    return text, hits


def _apply_once(text: str, tmap: TokenMap, gap: str) -> tuple[str, int]:
    hits = 0
    for real, pseudo in tmap.entity_pairs():
        if real in text:
            hits += text.count(real)
            text = text.replace(real, pseudo)
    for alias, token in tmap.aliases():
        rx = _alias_regex(alias, gap)

        def _sub(segment: str) -> str:
            nonlocal hits
            segment, n = rx.subn(token, segment)  # noqa: B023 — consumed immediately
            hits += n
            return segment

        text = _outside_tokens(text, _sub)
    # Second pass: bare-substring scrub for identifying person names, so
    # 'rileys_phone' / 'person.rileyh' style concatenations cannot slip through.
    for alias, token in tmap.substring_aliases():
        rx = re.compile(_spelled(alias, gap), re.IGNORECASE)

        def _sub2(segment: str) -> str:
            nonlocal hits
            segment, n = rx.subn(token, segment)  # noqa: B023 — consumed immediately
            hits += n
            return segment

        text = _outside_tokens(text, _sub2)
    text, more = _short_names(text, tmap, gap)
    return text, hits + more


def rehydrate(text: str, tmap: TokenMap) -> str:
    """Inverse of apply_map — house-side only. Token -> first alias; pseudo id ->
    real id. Longest-first so a pseudo id that prefixes another can't corrupt it."""
    subs: list[tuple[str, str]] = []
    for entry in tmap.entries:
        if entry.aliases:
            subs.append((entry.token, entry.aliases[0]))
        subs.extend((pseudo, real) for real, pseudo in entry.entity_ids.items())
    for old, new in sorted(subs, key=lambda p: len(p[0]), reverse=True):
        text = text.replace(old, new)
    return text


_NAME_OR_MONTH = {"April", "May", "June", "August"}
_DAY = r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?"
# "May 3", "May 3-5" and "May 2027", but not "May 555-0100", "May 5:30" or "May 5 pm"
_DATE_AFTER = re.compile(
    rf"\s+(?:{_DAY}(?!\w|:\d|\s*[ap]\.?m\b|[-.]\d{{3}}|[\s(]+\d{{3}}(?!\d))"
    r"|(?:19|20)\d\d(?!\w|[-.:]\d|[\s(]+\d))", re.IGNORECASE)
# "3 May", "3-5 May" and "3rd of May", but not "555-0100 May"
_DATE_BEFORE = re.compile(
    rf"(?<![\w.:$/-])(?:{_DAY}\s?[-–]\s?)?{_DAY}\s+(?:of\s+)?$", re.IGNORECASE)


def _is_date(start: int, end: int, text: str) -> bool:
    return bool(_DATE_AFTER.match(text, end)
                or _DATE_BEFORE.search(text[max(0, start - 24):start]))


def _places(span: str, text: str) -> list[tuple[int, int]]:
    """Everywhere a flagged span stands, glued to other text or not. Line breaks and
    capitals do not matter, except for one plain word: "Will" is a name and "will"
    is not. A short one that starts a longer word is left there if it also stands
    alone: "Bea" is not in "Beach", but "Kowalski" is in "Kowalskis". A teacher
    called May does not take "May 3" out of a mail."""
    pattern = r"\s+".join(map(re.escape, span.split()))
    if not span.strip().isalpha():
        return [m.span() for m in re.finditer(pattern, text, re.IGNORECASE)]
    places = [m.span() for m in re.finditer(pattern, text)]
    if span.strip() in _NAME_OR_MONTH:
        places = [(a, b) for a, b in places if not _is_date(a, b, text)]
    alone = [(a, b) for a, b in places if not text[b:b + 1].islower()]
    return alone if alone and len(span.strip()) < 5 else places


def redact_spans(text: str, spans: list[str], known_tokens: frozenset[str] = frozenset()) -> str:
    """Replace model-flagged spans with numbered redaction markers. Spans that
    overlap ("Jane", "Jane Doe") go together, so no piece of one is left. KNOWN
    tokens stay whole: a small model also reports "P_KID2" out of "[[P_KID2]]".
    Anything else in double brackets goes with its brackets."""
    tokens = [m.span() for m in TOKEN_RE.finditer(text)]
    known = [(a, b) for a, b in tokens if text[a:b] in known_tokens]
    found = []
    for i, span in enumerate(s for s in spans if s and s.strip()):
        for start, end in _places(span, text):
            if any(a <= start and end <= b for a, b in known):
                continue
            touched = [t for t in tokens if t[0] < end and start < t[1]]
            found.append((min([start, *(a for a, _ in touched)]),
                          max([end, *(b for _, b in touched)]), i))
    out, done = "", 0
    for start, end, i in sorted(found, key=lambda f: (f[0], -f[1])):
        if start >= done:
            out += text[done:start] + f"[[REDACTED_{i}]]"
        done = max(done, end)
    return out + text[done:]


def _neutralize_tokens(text: str, known_tokens: frozenset[str]) -> str:
    """Remove KNOWN tokens (they are the safe form) but UNWRAP unknown ones:
    a smuggled [[P_RILEY]] becomes ' P RILEY ' and gets scanned as plain text."""

    def repl(m: re.Match) -> str:
        tok = m.group(0)
        if tok in known_tokens or REDACTED_RE.fullmatch(tok):
            return " "
        return " " + tok[2:-2].replace("_", " ") + " "

    return TOKEN_RE.sub(repl, text)


def assert_clean(text: str, tmap: TokenMap) -> None:
    """Hard-fail if any alias or real entity id survives. The final deterministic gate."""
    for real, _pseudo in tmap.entity_pairs():
        if real in text:
            raise ScrubLeakError(f"real entity id survived scrub: {real!r}")
    stripped = _neutralize_tokens(text, tmap.tokens())
    for alias, _token in tmap.aliases():
        if _alias_regex(alias).search(stripped):
            raise ScrubLeakError(f"alias survived scrub (len={len(alias)})")
    lowered = stripped.lower()
    for alias, _token in tmap.substring_aliases():
        if alias.lower() in lowered:
            raise ScrubLeakError(f"person name survived scrub as substring (len={len(alias)})")
    if _short_names(stripped, tmap)[1]:
        raise ScrubLeakError("a short person name survived scrub, glued to something")


def _hash(salt: str, phrase: str) -> str:
    return hashlib.sha256((salt + phrase.strip().lower()).encode("utf-8")).hexdigest()


# Generic words that may appear inside a person alias ("Grandma Pat") but are
# not identifying on their own — hashing them would false-positive everywhere.
_PER_WORD_STOPWORDS = {
    "the", "dad", "mom", "mama", "papa", "grandma", "grandpa", "nana", "aunt",
    "uncle", "mrs", "mr", "miss", "coach", "baby", "kiddo",
}


def salted_alias_hashes(tmap: TokenMap) -> list[str]:
    """Hashes the cloud egress guard compares against. One per full alias; for
    PERSON aliases additionally one per name-word (>=4 chars, minus generic
    family words) so a leaked bare surname still trips the wire without turning
    common English words into alarms."""
    out: set[str] = set()
    for entry in tmap.entries:
        for alias in entry.aliases:
            if not alias.strip():
                continue
            # A generic family word used as a placeholder alias ("Grandma",
            # "Dad") stays in the map for REHYDRATION but must never arm a
            # hash: models legitimately write those words in prose, and the
            # guard would block every mention. (Live incident: the planner
            # writing the English word for [[P_GRANDMA]] tripped 2 matches.)
            if alias.strip().lower() in _PER_WORD_STOPWORDS:
                continue
            out.add(_hash(tmap.salt, alias))
            if (entry.kind == "person" and 2 <= len(alias) < SUBSTRING_MIN_LEN
                    and unicodedata.normalize("NFC", alias).isalpha() and f"{alias.lower()}s" not in _NOT_A_NAME):
                out.add(_hash(tmap.salt, f"{alias}s"))      # "Sams dentist"
            words = alias.split()
            if entry.kind == "person" and len(words) > 1:
                for w in words:
                    if len(w) >= 4 and w.lower() not in _PER_WORD_STOPWORDS:
                        out.add(_hash(tmap.salt, w))
    return sorted(out)


def scan_hashed(
    text: str,
    salt: str,
    alias_hashes: set[str],
    max_ngram: int = 3,
    known_tokens: frozenset[str] = frozenset(),
) -> int:
    """Cloud-side: count words/ngrams of text whose salted hash is a known alias hash.

    The configured alias set is stored as salted hashes rather than plaintext.
    KNOWN tokens are the safe form and are skipped; an UNKNOWN [[...]] (e.g. a
    model-invented [[P_RILEY]]) is unwrapped and scanned as plain text. The word
    regex is unicode-aware so non-ASCII names are not invisible.
    Returns the number of matches. 0 means that no listed name stands alone as a word.
    """
    text = _neutralize_tokens(text, known_tokens)
    words = re.findall(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", text, re.UNICODE)
    lowered = [w.lower() for w in words]
    matches = 0
    for n in range(1, max_ngram + 1):
        for i in range(len(lowered) - n + 1):
            phrase = " ".join(lowered[i : i + n])
            if _hash(salt, phrase) in alias_hashes:
                matches += 1
    return matches
