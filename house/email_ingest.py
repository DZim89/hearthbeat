"""Watched-folder school-email ingest. Drop a real .eml into data/school_inbox/
and it goes: parse -> mail_guard (rules + local model) -> deep_scrub (map +
local Gemma + map) -> Firestore. An email the guard holds stops here: the file
moves to held/ and nothing it says leaves the house.
This is the beat where Gemma is load-bearing: it catches the PII the family
map cannot know (a teacher's name, a phone number)."""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timedelta, timezone
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path

from google.cloud import firestore

from app.stores import MAIL, db
from house import config, events, mail_guard, scrub
from house.privacy_gateway import deep_scrub_parts


class NotMoved(Exception):
    """The mail was sent, held or given up on; only moving its file failed.
    Later tries just move it. Screening it again could end differently."""

    def __init__(self, doc_id: str, folder: str):
        super().__init__(f"could not move a mail to {folder}/")
        self.doc_id, self.folder = doc_id, folder


def _finish(path: Path, doc_id: str, folder: str) -> None:
    try:
        # A person can have been told about a mail while its file was stuck.
        mail_guard.shelve(path, "told" if mail_guard.was_told(path) else folder)
        mail_guard.forget(path)
    except OSError as e:
        if folder != "processed":
            mail_guard.set_aside_in_place(path)
        raise NotMoved(doc_id, folder) from e


def _doc_id(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def _arrived(path: Path) -> datetime | None:
    """house/mailboxes.py puts the time that the mail service gave into the name of the file. What the
    mail itself says about its date is not used. None for a file that a person put here."""
    named = re.fullmatch(r"mail-[0-9a-f]{24}-(\d{9,10})\.eml", path.name)
    at = datetime.fromtimestamp(int(named[1]), timezone.utc) if named else None
    now = datetime.now(timezone.utc)
    return at if at and now - timedelta(days=30) < at <= now else None


def ingest_file(path: Path) -> None:
    config.refuse_save_only()
    raw = path.read_bytes()
    msg = BytesParser(policy=email_policy.default).parsebytes(raw)
    doc_id = _doc_id(raw)

    # Raises when no local model gives a usable verdict: the file stays put and
    # is retried, exactly like an unusable PII pass.
    tmap = scrub.load_map_for_upload(config.TOKEN_MAP_PATH)
    screened = mail_guard.screen(mail_guard.read_mail(msg), tmap)
    if screened.held:
        events.emit(
            "school_mail_held", doc_id=doc_id, reasons=screened.reasons,
            screen_tier=screened.tier,
        )
        print(f"[ingest] mail {doc_id} HELD for a person: {', '.join(screened.reasons)}")
        _finish(path, doc_id, "held")
        return

    scrub_subject, scrub_body = deep_scrub_parts(screened.subject, screened.body)
    map_hits = screened.map_hits + scrub_subject.map_hits + scrub_body.map_hits

    db().collection(MAIL).document(doc_id).set(
        {
            "subject": scrub_subject.text,
            "body": scrub_body.text + screened.note,
            "received_at": _arrived(path) or firestore.SERVER_TIMESTAMP,
            "screen": {"version": mail_guard.GUARD_VERSION, "tier": screened.tier},
            "scrub_meta": {
                "map_hits": map_hits,
                "model_spans": scrub_subject.model_spans + scrub_body.model_spans,
                "tier": scrub_body.tier,
            },
        }
    )
    events.emit(
        "school_mail_ingested",
        doc_id=doc_id,
        map_hits=map_hits,
        model_spans=scrub_subject.model_spans + scrub_body.model_spans,
        privacy_tier=scrub_body.tier,
        screen_tier=screened.tier,
    )
    print(
        f"[ingest] {path.name}: map_hits={map_hits} "
        f"gemma_spans={scrub_body.model_spans + scrub_subject.model_spans} tier={scrub_body.tier}"
    )
    _finish(path, doc_id, "processed")


MAX_TRIES = 10  # with the waits below, about 40 minutes: a model restart is shorter


def _wait_after(tries: int) -> float:
    return min(10 * 2 ** (tries - 1), 600)


def ingest_waiting(retries: dict[str, tuple], now: float) -> None:
    """One pass over the folder. `retries` maps a path to (tries, not before,
    (id, folder) of a mail that only has to be moved, or None)."""
    for path in sorted(config.WATCH_DIR.glob("*.eml")):
        tries, not_before, done = retries.get(str(path), (0, 0.0, None))
        if now < not_before:
            continue
        try:
            if done and done[0] == _doc_id(path.read_bytes()):
                _finish(path, *done)
            else:
                if done:               # another mail took this name: start its count anew
                    tries, done = 0, None
                    mail_guard.forget(path)
                ingest_file(path)
            retries.pop(str(path), None)
        except Exception as e:  # noqa: BLE001
            tries += 1
            done = (e.doc_id, e.folder) if isinstance(e, NotMoved) else done
            retries[str(path)] = (tries, now + _wait_after(tries), done)
            print(f"[ingest] a mail failed (try {tries}/{MAX_TRIES}): {type(e).__name__}: {e}")
            if tries < MAX_TRIES or done:
                continue      # sent mail never goes to failed/: nobody has to read it
            if tries == MAX_TRIES:
                events.emit("school_mail_failed", tries=tries, error=type(e).__name__)
            try:              # a person is told: held_notice()
                doc_id = _doc_id(path.read_bytes())
                _finish(path, doc_id, "failed")
                retries.pop(str(path), None)
            except NotMoved as stuck:
                retries[str(path)] = (tries, now + _wait_after(tries), (stuck.doc_id, "failed"))
            except OSError as unreadable:
                mail_guard.set_aside_in_place(path)
                print(f"[ingest] could not read a mail to set it aside: {unreadable}")


def main() -> None:
    config.refuse_save_only()
    config.WATCH_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[ingest] watching {config.WATCH_DIR}")
    retries: dict[str, tuple] = {}
    while True:
        ingest_waiting(retries, time.monotonic())
        time.sleep(10)


if __name__ == "__main__":
    main()
