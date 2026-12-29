"""Reads the family's mail accounts, and puts mail about the family where house/email_ingest.py finds it.

    python -m house.mailboxes --sign-in home      once per account, in your own browser
    python -m house.mailboxes --look              sorts the last days, and changes and uploads nothing

Google and Microsoft are asked for permission to read, and for nothing else. An account that
could do more is refused. This file has no way to send, mark, move or delete a mail: the only
requests besides reads are the ones for a new sign-in key. See docs/FAMILY_SOURCES.md.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx
import yaml

from app import untrusted
from house import config, events, family, ha, mail_guard, outbox, scrub

DAYS = 3                        # how far back to look
MAX_DAYS = 12                   # after a longer break, back to the last complete round, but no further than this
FORGET_AFTER = timedelta(days=14)       # longer than MAX_DAYS, so nothing is looked at twice
SAME_MAIL_WITHIN = timedelta(hours=12)  # one school mail in two inboxes. A daily reminder comes again later
MAX_TRIES = 5                   # for a mail that the local model cannot sort
MAX_PAGES = 60                  # of 100
TELL_AFTER = timedelta(hours=24)
MICROSOFT_FOLDERS_TO_SKIP = ("junkemail", "deleteditems", "sentitems", "drafts", "outbox")


@dataclass(frozen=True)
class Provider:
    sign_in: str
    token: str
    api: str
    scopes: tuple[str, ...]
    allowed: frozenset[str]     # what the answer may grant. Anything more, and the sign-in is thrown away
    extra: tuple[tuple[str, str], ...] = ()


GOOGLE = Provider(
    "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
    "https://gmail.googleapis.com/gmail/v1/users/me/",
    ("https://www.googleapis.com/auth/gmail.readonly",),
    frozenset({"https://www.googleapis.com/auth/gmail.readonly"}),
    (("access_type", "offline"), ("prompt", "consent")),
)
MICROSOFT = Provider(
    "https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize",
    "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
    "https://graph.microsoft.com/v1.0/me/",
    ("https://graph.microsoft.com/Mail.Read", "offline_access", "openid", "email", "profile"),
    frozenset({"mail.read", "offline_access", "openid", "email", "profile"}),
    (("prompt", "select_account"),),
)
PROVIDERS = {"google": GOOGLE, "microsoft": MICROSOFT}


class SignInNeeded(RuntimeError):
    """The account's permission is missing or no longer works. Only its owner can give a new one."""


@dataclass(frozen=True)
class Mailbox:
    label: str                  # a word of the family's own, like "home". Used in messages to the lead
    kind: str
    address: str                # so that the wrong account cannot be signed in by mistake
    strict: bool = False        # mostly not about the family, like a work inbox


@dataclass(frozen=True)
class Sources:
    mailboxes: tuple[Mailbox, ...] = ()
    calendars: tuple[tuple[str, bool], ...] = ()        # (entity, only what is about the family)
    rules: family.Rules = family.Rules()


class _NoDoubles(yaml.SafeLoader):
    """YAML lets a second list of the same name replace the first one without a word."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys = [self.construct_object(k, deep=True) for k, _ in node.value]
        if twice := [k for k in keys if keys.count(k) > 1]:
            raise ValueError(f"the sources file has {twice[0]!r} twice")
        return super().construct_mapping(node, deep)


def _part(row: Any, where: str, **kinds: type) -> dict[str, Any]:
    """A misspelt word or a "true" in quotes could quietly open what should stay closed, so neither is let through."""
    if row is None:
        return {}
    if not isinstance(row, dict):
        raise ValueError(f"{where} in the sources file has the wrong shape")
    row = {k: v for k, v in row.items() if v is not None}
    for key, value in row.items():
        if key not in kinds:
            raise ValueError(f"{where} in the sources file has {key!r}, which is not one of: {', '.join(kinds)}")
        if not isinstance(value, kinds[key]):
            raise ValueError(f"{key!r} of {where} in the sources file has the wrong form")
    return row


def load(tmap: scrub.TokenMap | None = None) -> Sources:
    """Empty when the house has no such file. A mistake in it stops everything, with a reason."""
    if config.SOURCES_PATH is None or not config.SOURCES_PATH.exists():
        return Sources()
    data = _part(yaml.load(config.SOURCES_PATH.read_text(encoding="utf-8"), _NoDoubles), "the file",
                 mailboxes=dict, calendars=dict, family_senders=list, never_senders=list)
    boxes, calendars = [], []
    for label, row in data.get("mailboxes", {}).items():
        row = _part(row, f"mailbox {label!r}", kind=str, address=str, strict=bool)
        boxes.append(Mailbox(str(label), row.get("kind", ""), row.get("address", "").strip().lower(), row.get("strict", False)))
    for entity, row in data.get("calendars", {}).items():
        calendars.append((str(entity), _part(row, f"calendar {entity!r}", only_family=bool).get("only_family", False)))
    senders, never = (tuple(str(s).strip().lower().lstrip("@") for s in data.get(key, []))
                      for key in ("family_senders", "never_senders"))
    for box in boxes:
        if box.kind not in PROVIDERS or "@" not in box.address or not re.fullmatch(r"[\w-]{1,40}", box.label):
            raise ValueError(f"mailbox {box.label!r} needs a plain name, an address and a kind: {', '.join(PROVIDERS)}")
    if any(not entity.startswith("calendar.") for entity, _ in calendars):
        raise ValueError("every calendar in the sources file starts with 'calendar.'")
    return Sources(tuple(boxes), tuple(calendars), family.Rules(senders, never, family.family_names(tmap) if tmap else ()))


# ---- signing in -------------------------------------------------------------

def _private_write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _key_path(box: Mailbox) -> Path:
    if not config.MAIL_KEYS_DIR.is_absolute() or config.MAIL_KEYS_DIR.resolve().is_relative_to(config.REPO_ROOT.resolve()):
        raise ValueError("MAIL_KEYS_DIR has to be a full path outside this folder, so that the keys are never published")
    return config.MAIL_KEYS_DIR / f"{box.label}.json"


def _client(box: Mailbox) -> dict[str, str]:
    client_id, secret = {"google": (config.GOOGLE_MAIL_CLIENT_ID, config.GOOGLE_MAIL_CLIENT_SECRET),
                         "microsoft": (config.MICROSOFT_MAIL_CLIENT_ID, "")}[box.kind]
    if not client_id:
        raise SignInNeeded(f"{box.kind.upper()}_MAIL_CLIENT_ID is not set")
    return {"client_id": client_id, **({"client_secret": secret} if secret else {})}


def _ask_for_key(box: Mailbox, **form: str) -> dict[str, Any]:
    """The only request here that is not a read. It goes to the provider's own sign-in address."""
    r = httpx.post(PROVIDERS[box.kind].token, data={**_client(box), **form}, timeout=30)
    if r.status_code in (400, 401):
        try:
            why = str(r.json().get("error", ""))
        except (ValueError, AttributeError):
            why = ""
        if why in ("invalid_grant", "invalid_client", "unauthorized_client", "interaction_required", "consent_required"):
            raise SignInNeeded(why)
    r.raise_for_status()
    answer = r.json()
    granted = {s.lower().removeprefix("https://graph.microsoft.com/") if box.kind == "microsoft" else s
               for s in str(answer.get("scope", "")).split()}
    if granted - PROVIDERS[box.kind].allowed:
        raise SignInNeeded("this sign-in may do more than read mail, so it is not used")
    return answer


def _access(box: Mailbox) -> str:
    try:
        saved = json.loads(_key_path(box).read_text(encoding="utf-8"))
        refresh = str(saved["refresh_token"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SignInNeeded("not signed in yet") from e
    if saved.get("address") != box.address:
        raise SignInNeeded("signed in with another address")
    answer = _ask_for_key(box, grant_type="refresh_token", refresh_token=refresh)
    if answer.get("refresh_token", refresh) != refresh:         # Microsoft gives a new one each time
        _private_write(_key_path(box), {**saved, "refresh_token": answer["refresh_token"]})
    return str(answer["access_token"])


def _get(box: Mailbox, access: str, url: str, **params: str) -> httpx.Response:
    api = PROVIDERS[box.kind].api
    url = url if url.startswith("https://") else api + url
    if not url.startswith(api):                 # a "next page" address comes from outside
        raise ValueError("an address outside the mail service")
    r = httpx.get(url, params=params or None, headers={"Authorization": f"Bearer {access}"}, timeout=60)
    if r.status_code == 401:
        raise SignInNeeded("the permission was taken back")
    r.raise_for_status()
    return r


def _whose(box: Mailbox, answer: dict[str, Any]) -> str:
    """The address that was really signed in."""
    if box.kind == "google":
        return str(_get(box, answer["access_token"], "profile").json()["emailAddress"]).lower()
    try:
        body = str(answer["id_token"]).split(".")[1]        # straight from the provider over TLS, so not checked again
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (KeyError, IndexError, ValueError):
        return ""                                           # then it is not the right account
    return str(claims.get("email") or claims.get("preferred_username") or "").lower()


def sign_in(box: Mailbox, wait_for_answer: Callable[[str], tuple[str, str]], show=print) -> None:
    """Opens nothing by itself: the owner opens the address in their own browser and agrees there."""
    provider, verifier, state = PROVIDERS[box.kind], secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    client = _client(box)

    def address(back: str) -> str:
        return provider.sign_in + "?" + urlencode({
            "client_id": client["client_id"], "redirect_uri": back, "response_type": "code",
            "scope": " ".join(provider.scopes), "state": state, "login_hint": box.address, "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(),
            **dict(provider.extra)})

    back, query = wait_for_answer(address)
    got = {k: v[0] for k, v in parse_qs(query).items()}
    if not secrets.compare_digest(got.get("state", ""), state):
        raise SignInNeeded("the answer does not belong to this sign-in")
    if "code" not in got:
        raise SignInNeeded(f"not agreed: {re.sub(r'[^a-z_]', '', got.get('error', ''))}")
    answer = _ask_for_key(box, grant_type="authorization_code", code=got["code"], redirect_uri=back, code_verifier=verifier)
    if not answer.get("refresh_token"):
        raise SignInNeeded("no lasting permission was given")
    if (who := _whose(box, answer)) != box.address:
        raise SignInNeeded(f"{who or 'another account'} was signed in, and not {box.address}. Nothing was saved")
    _private_write(_key_path(box), {"address": who, "refresh_token": answer["refresh_token"]})
    show(f"[mail] {box.label}: signed in, for reading only")


def _wait_on_this_machine(address: Callable[[str], str]) -> tuple[str, str]:
    """One answer from the browser on this machine. Listens on this machine only."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    answers: list[str] = []

    class Once(BaseHTTPRequestHandler):
        timeout = 5             # a browser can open a second connection and say nothing on it

        def do_GET(self) -> None:  # noqa: N802
            query = urlsplit(self.path).query
            if "state=" in query:
                answers.append(query)
            self.send_response(200 if answers else 404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Done. You can close this page." if answers else b"")

        def log_message(self, *args: Any) -> None:      # it would print the code
            pass

    with HTTPServer(("127.0.0.1", 0), Once) as server:
        back = f"http://localhost:{server.server_port}"
        print(f"\nOpen this in your browser, on this machine:\n\n{address(back)}\n")
        server.timeout, stop_at = 5, time.monotonic() + 600
        while not answers:
            if time.monotonic() > stop_at:
                raise SignInNeeded("nobody signed in within ten minutes")
            server.handle_request()
    return back, answers[0]


# ---- reading ----------------------------------------------------------------

@dataclass(frozen=True)
class Raw:
    id: str
    fetch: Callable[[], tuple[bytes, datetime]]         # the mail as a file, and when it arrived


def _google(box: Mailbox, access: str, since: datetime) -> Iterator[Raw]:
    def fetch(mail_id: str) -> tuple[bytes, datetime]:
        got = _get(box, access, f"messages/{quote(mail_id, safe='')}", format="raw").json()
        raw = got["raw"]
        return (base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)),
                datetime.fromtimestamp(int(got["internalDate"]) / 1000, timezone.utc))

    page: dict[str, str] = {}
    for _ in range(MAX_PAGES):          # spam and the bin are left out by Google itself
        got = _get(box, access, "messages", q=f"after:{int(since.timestamp())} -in:sent -in:drafts -in:chats",
                   maxResults="100", **page).json()
        for m in got.get("messages") or []:
            yield Raw(m["id"], lambda i=m["id"]: fetch(i))
        if not got.get("nextPageToken"):
            return
        page = {"pageToken": got["nextPageToken"]}
    raise ValueError("more mail than expected")


def _microsoft(box: Mailbox, access: str, since: datetime) -> Iterator[Raw]:
    skip = {_get(box, access, f"mailFolders/{name}", **{"$select": "id"}).json()["id"] for name in MICROSOFT_FOLDERS_TO_SKIP}

    def fetch(mail_id: str, at: str) -> tuple[bytes, datetime]:
        return (_get(box, access, f"messages/{quote(mail_id, safe='')}/$value").content,
                datetime.fromisoformat(at.replace("Z", "+00:00")))

    url, params = "messages", {"$filter": f"receivedDateTime ge {since.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                               "$select": "id,parentFolderId,isDraft,receivedDateTime", "$top": "100"}
    for _ in range(MAX_PAGES):
        got = _get(box, access, url, **params).json()
        for m in got.get("value") or []:
            if not m.get("isDraft") and m.get("parentFolderId") not in skip:
                yield Raw(m["id"], lambda i=m["id"], at=m["receivedDateTime"]: fetch(i, at))
        if not got.get("@odata.nextLink"):
            return
        url, params = got["@odata.nextLink"], {}
    raise ValueError("more mail than expected")


_READ = {"google": _google, "microsoft": _microsoft}


# ---- what was already looked at ---------------------------------------------

# By hash: when a mail was looked at, when the same words arrived, how often sorting failed, since when a mail
# cannot be fetched. By mailbox: since when it fails and what was said, and the last complete round.
_PARTS = ("seen", "same", "tries", "stuck", "failing", "done")


def _load_state() -> dict[str, Any]:
    """Holds hashes and times, and nothing that says who wrote or about what."""
    try:
        data = json.loads(config.MAIL_STATE_PATH.read_text(encoding="utf-8"))
        return {part: dict(data[part]) for part in _PARTS}
    except FileNotFoundError:
        return {part: {} for part in _PARTS}
    except (OSError, ValueError, KeyError, TypeError) as e:     # then the last days are sorted once more
        print(f"[mail] the list of sorted mail could not be read: {type(e).__name__}")
        return {part: {} for part in _PARTS}


def _save_state(state: dict[str, Any], now: datetime) -> None:
    oldest = (now - FORGET_AFTER).timestamp()
    state["seen"] = {k: t for k, t in state["seen"].items() if t >= oldest}
    state["same"] = {k: left for k, times in state["same"].items() if (left := [t for t in times if t >= oldest])}
    for part in ("tries", "stuck"):
        state[part] = {k: n for k, n in state[part].items() if k not in state["seen"]}
    _private_write(config.MAIL_STATE_PATH, state)


def _hash(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24]


def _same_as(sender: str, subject: str, body: str, files: str) -> str:
    """The same for one mail sent to two addresses. Each copy often has links and an
    address of its own, so those do not count."""
    words = untrusted.strip_links(untrusted.canonicalize(f"{subject}\n{body}")[0]).split()
    text = " ".join(w for w in words if "@" not in w)
    return _hash(sender.lower(), re.sub(r"[\W_]+", " ", text).strip().lower(), files)


# ---- one round --------------------------------------------------------------

def _content(part: Any) -> str:
    """Of an attachment. A mail that was forwarded as a file holds further parts, and no text of its own."""
    inside = part.get_payload()
    who = "".join(f"{k}: {v}\n" for k, v in part.raw_items() if k.lower() in ("from", "date", "subject"))      # as written, also a broken one
    return who + ("".join(map(_content, inside)) if isinstance(inside, list) else str(inside))


def _readable(raw: bytes) -> tuple[str, str, str, str]:
    """(sender, subject, body) as a person sees them, and a hash of what is attached."""
    msg = BytesParser(policy=email_policy.default).parsebytes(raw)
    mail = mail_guard.read_mail(msg)
    sender = " ".join(str(msg.get("from", "")).split())[:200]
    files = _hash(*map(_content, msg.iter_attachments())) if msg.is_multipart() else ""
    return sender, " ".join(mail.subject.split()), mail.body, files


def _hand_over(raw: bytes, name: str, folder: Path) -> None:
    """Whole or not at all: the intake looks for *.eml every few seconds."""
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{name}.part"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(raw)
    os.replace(tmp, folder / f"{name}.eml")


def _no_longer_held(same: str) -> None:
    """Another inbox could sort this mail, so nobody has to read the copy that was set aside."""
    for path in (config.WATCH_DIR / "failed").glob("mail-*.eml"):
        try:
            if _same_as(*_readable(path.read_bytes())) == same:
                mail_guard.mark_told([path])
        except Exception as e:  # noqa: BLE001      then a person is told about it, as before
            print(f"[mail] a mail that was set aside could not be compared: {type(e).__name__}")


def _since(box: Mailbox, state: dict[str, Any], now: datetime) -> datetime:
    done = datetime.fromtimestamp(state["done"].setdefault(box.label, (now - timedelta(days=DAYS - 1)).timestamp()), timezone.utc)
    return max(now - timedelta(days=MAX_DAYS), min(now - timedelta(days=DAYS), done - timedelta(days=1)))


def _read_one(box: Mailbox, rules: family.Rules, state: dict[str, Any], now: datetime) -> dict[str, int]:
    counts, told = {"kept": 0, "left out": 0, "twice": 0, "unsure": 0}, False
    open_mail = False           # one that has to be tried again. Then the next round goes back as far as this one

    def settled(key: str) -> None:
        state["seen"][key] = now.timestamp()
        _save_state(state, now)

    for mail in _READ[box.kind](box, _access(box), _since(box, state, now)):
        key = _hash(box.label, mail.id)
        if key in state["seen"]:
            continue
        try:
            raw, arrived = mail.fetch()
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (403, 429):    # not allowed, or too many requests: that is about the account
                raise
            if e.response.status_code in (404, 410):    # deleted a moment ago
                continue
            counts["unsure"] += 1
            if now.timestamp() - state["stuck"].setdefault(key, now.timestamp()) >= TELL_AFTER.total_seconds():
                if not told:
                    outbox.add_note(f"I can't open some mail in your \"{box.label}\" inbox. Please have a look there yourself.")
                told = True
                settled(key)
            else:
                open_mail = True
            continue
        name = f"mail-{key}-{int(arrived.timestamp())}"
        try:
            sender, subject, body, files = _readable(raw)
        except Exception as e:  # noqa: BLE001      one odd mail must not stop the inbox: a person is told
            print(f"[mail] a mail could not be opened ({type(e).__name__}), so it is held")
            counts["unsure"] += 1
            _hand_over(raw, name, config.WATCH_DIR / "failed")
            settled(key)
            continue
        same = _same_as(sender, subject, body, files)
        if any(abs(t - arrived.timestamp()) <= SAME_MAIL_WITHIN.total_seconds() for t in state["same"].get(same, [])):
            counts["twice"] += 1
            settled(key)
            continue
        try:
            kept, folder = bool(family.why_kept(f"{subject}\n\n{body}", rules, sender, box.strict)), config.WATCH_DIR
        except family.NoModel:
            raise
        except Exception as e:  # noqa: BLE001
            state["tries"][key] = state["tries"].get(key, 0) + 1
            counts["unsure"] += 1
            if state["tries"][key] < MAX_TRIES:
                print(f"[mail] a mail could not be sorted ({type(e).__name__}), so it is tried again")
                open_mail = True
                continue
            kept, folder = True, config.WATCH_DIR / "failed"        # a person is told: held_notice() counts this folder
        else:
            counts["kept" if kept else "left out"] += 1
        if kept:        # what one inbox left out can still be kept by another, which may be less strict
            _hand_over(raw, name, folder)
            if folder == config.WATCH_DIR:      # one that could not be sorted may still be, in another inbox
                state["same"].setdefault(same, []).append(arrived.timestamp())
                _no_longer_held(same)
        settled(key)
    if not open_mail:
        state["done"][box.label] = now.timestamp()
    return counts


NO_MODEL = "the local model"        # not a possible name of a mailbox


def _went_wrong(what: str, now_or_later: str, note: str, state: dict[str, Any], now: datetime) -> None:
    """The lead hears about it once: "now" if only they can fix it, "later" after a day. After
    "later" there can still come a "now", which asks for something else."""
    row = state["failing"].setdefault(what, {"since": now.timestamp(), "told": ""})
    waited = now.timestamp() - row["since"] >= TELL_AFTER.total_seconds()
    if row["told"] in ("now", now_or_later) or now_or_later == "later" and not waited:
        return
    outbox.add_note(note)
    row["told"] = now_or_later


def read_all(now: datetime | None = None) -> dict[str, str]:
    """Every account by itself, so that one that fails does not stop the rest."""
    config.refuse_save_only()
    now = now or datetime.now(timezone.utc)
    sources = load(scrub.load_map_for_upload(config.TOKEN_MAP_PATH))
    state, outcome = _load_state(), {}
    _save_state(state, now)         # raises if it cannot be written: then the same mail would be handed over every time

    def went_wrong(*args: Any) -> None:
        try:
            _went_wrong(*args, state, now)
        except Exception as e:  # noqa: BLE001     the others are still read, and it is tried again next round
            print(f"[mail] could not leave a note about it: {type(e).__name__}")

    away = False
    for box in sources.mailboxes:
        try:
            counts = _read_one(box, sources.rules, state, now)
            state["failing"].pop(box.label, None)
            outcome[box.label] = ", ".join(f"{n} {what}" for what, n in counts.items() if n) or "nothing new"
            if any(counts.values()):
                events.emit("mailbox_read", **{k.replace(" ", "_"): v for k, v in counts.items()})
        except family.NoModel as e:
            outcome[box.label] = "not sorted: no local model"
            print(f"[mail] the local model does not answer ({e}), so no mail is sorted now")
            went_wrong(NO_MODEL, "later", "I haven't been able to sort any mail for a day, because the model at home doesn't "
                                          "answer. I keep trying, but new mail is not in your plan.")
            away = True
        except Exception as e:  # noqa: BLE001
            outcome[box.label] = f"failed: {type(e).__name__}"
            print(f"[mail] {box.label} not read: {type(e).__name__}")
            if isinstance(e, SignInNeeded):
                went_wrong(box.label, "now", f"I can't read your \"{box.label}\" inbox any more. It needs you to sign in again. "
                                             "The others are still read.")
            else:
                went_wrong(box.label, "later", f"I haven't been able to read your \"{box.label}\" inbox for a day. I keep trying.")
        try:
            _save_state(state, now)
        except OSError as e:
            print(f"[mail] the list of sorted mail could not be saved ({type(e).__name__}), so this round stops")
            break
        if away:
            break
    else:
        if state["failing"].pop(NO_MODEL, None):
            _save_state(state, now)
    return outcome


def look(days: int, now: datetime | None = None) -> dict[str, str]:
    """What would be kept and what not, in a file for the lead. Nothing is handed over or remembered."""
    config.SAVE_ONLY = True
    now = now or datetime.now(timezone.utc)
    sources, outcome = load(scrub.load_map(config.TOKEN_MAP_PATH)), {}
    name = f"mail-{datetime.now():%Y-%m-%d-%H%M%S}.txt"
    for box in sources.mailboxes:
        lines: list[str] = []
        counts = {"kept": 0, "left out": 0, "unsure": 0}
        try:
            for mail in _READ[box.kind](box, _access(box), now - timedelta(days=days)):
                sender = subject = "?"
                try:
                    sender, subject, body, _ = _readable(mail.fetch()[0])
                    what = "kept" if family.why_kept(f"{subject}\n\n{body}", sources.rules, sender, box.strict) else "left out"
                except (family.NoModel, SignInNeeded, httpx.TransportError):
                    raise
                except Exception:  # noqa: BLE001
                    what = "unsure"
                counts[what] += 1
                lines.append(f"{what:9} {sender} | {subject}")
            outcome[box.label] = ", ".join(f"{n} {what}" for what, n in counts.items())
        except Exception as e:  # noqa: BLE001
            outcome[box.label] = f"failed: {type(e).__name__}"
        ha.save_to_file(name, "\n".join([f"== {box.label}: {outcome[box.label]}", *sorted(lines), ""]))
        print(f"[mail] {box.label}: {outcome[box.label]}")
    print(f"[mail] nothing was changed or sent. The list is in {config.SAVED_DIR}")
    return outcome


def loop() -> None:
    while True:
        try:
            for label, how in read_all().items():
                print(f"[mail] {label}: {how}")
        except Exception as e:  # noqa: BLE001
            print(f"[mail] round failed: {type(e).__name__}")
        time.sleep(config.MAIL_SECONDS)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m house.mailboxes")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--sign-in", metavar="NAME", help="the name of a mailbox in the sources file")
    what.add_argument("--look", action="store_true", help="sort the last days and save a list on this machine only")
    parser.add_argument("--days", type=int, default=DAYS)
    args = parser.parse_args(argv)
    if args.look:
        sys.exit(any(how.startswith("failed") for how in look(args.days).values()))
    box = next((b for b in load().mailboxes if b.label == args.sign_in), None)
    if box is None:
        sys.exit(f"[mail] there is no mailbox called {args.sign_in!r} in the sources file")
    try:
        sign_in(box, _wait_on_this_machine)
    except SignInNeeded as e:
        sys.exit(f"[mail] {box.label}: not signed in, because {e}")


if __name__ == "__main__":
    main()
