"""Watched-folder school-email ingest. Drop a real .eml into data/school_inbox/
and it goes: parse -> mail_guard (rules + local model) -> deep_scrub (map +
local Gemma + map) -> Firestore. An email the guard holds stops here: the file
moves to held/ and nothing it says leaves the house.
This is the beat where Gemma is load-bearing: it catches the PII the family
map cannot know (a teacher's name, a phone number)."""

from __future__ import annotations

import hashlib
import time
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path

from google.cloud import firestore

from app.stores import MAIL, db
from house import config, events, mail_guard, scrub
from house.privacy_gateway import deep_scrub


class AlreadySent(Exception):
    """The mail went through; only moving its file failed. Carries its id."""


def _doc_id(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def ingest_file(path: Path) -> None:
    raw = path.read_bytes()
    msg = BytesParser(policy=email_policy.default).parsebytes(raw)
    doc_id = _doc_id(raw)

    # Raises when no local model gives a usable verdict: the file stays put and
    # is retried, exactly like an unusable PII pass.
    tmap = scrub.load_map(config.TOKEN_MAP_PATH)
    screened = mail_guard.screen(mail_guard.read_mail(msg), tmap)
    if screened.held:
        mail_guard.shelve(path, "held")
        events.emit(
            "school_mail_held", doc_id=doc_id, reasons=screened.reasons,
            screen_tier=screened.tier,
        )
        print(f"[ingest] mail {doc_id} HELD for a person: {', '.join(screened.reasons)}")
        return

    scrub_subject = deep_scrub(screened.subject)
    scrub_body = deep_scrub(screened.body)
    map_hits = screened.map_hits + scrub_subject.map_hits + scrub_body.map_hits

    db().collection(MAIL).document(doc_id).set(
        {
            "subject": scrub_subject.text,
            "body": scrub_body.text,
            "received_at": firestore.SERVER_TIMESTAMP,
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
    try:
        mail_guard.shelve(path, "processed")
    except OSError as e:
        raise AlreadySent(doc_id) from e
    print(
        f"[ingest] {path.name}: map_hits={map_hits} "
        f"gemma_spans={scrub_body.model_spans + scrub_subject.model_spans} tier={scrub_body.tier}"
    )


MAX_TRIES = 10  # with the waits below, about 40 minutes: a model restart is shorter


def _wait_after(tries: int) -> float:
    return min(10 * 2 ** (tries - 1), 600)


def ingest_waiting(retries: dict[str, tuple[int, float, str]], now: float) -> None:
    """One pass over the folder. `retries` maps a path to (tries, not before,
    id of the mail if it was already sent)."""
    for path in sorted(config.WATCH_DIR.glob("*.eml")):
        tries, not_before, sent = retries.get(str(path), (0, 0.0, ""))
        if now < not_before:
            continue
        try:
            if sent and sent == _doc_id(path.read_bytes()):
                mail_guard.shelve(path, "processed")   # only the move is left to do
            else:
                if sent:               # another mail took this name: start its count anew
                    tries, sent = 0, ""
                ingest_file(path)
            retries.pop(str(path), None)
        except Exception as e:  # noqa: BLE001
            tries += 1
            sent = str(e) if isinstance(e, AlreadySent) else sent
            retries[str(path)] = (tries, now + _wait_after(tries), sent)
            print(f"[ingest] a mail failed (try {tries}/{MAX_TRIES}): {type(e).__name__}: {e}")
            if tries < MAX_TRIES or sent:
                continue      # sent mail never goes to failed/: nobody has to read it
            try:
                mail_guard.shelve(path, "failed")  # a person is told: held_notice()
                events.emit("school_mail_failed", tries=tries, error=type(e).__name__)
                retries.pop(str(path), None)
            except OSError as move_error:
                print(f"[ingest] could not set the mail aside, will retry: {move_error}")


def main() -> None:
    config.WATCH_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[ingest] watching {config.WATCH_DIR}")
    retries: dict[str, tuple[int, float, str]] = {}
    while True:
        ingest_waiting(retries, time.monotonic())
        time.sleep(10)


if __name__ == "__main__":
    main()
