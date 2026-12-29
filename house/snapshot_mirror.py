"""HA -> Firestore mirror. Every 15 minutes the house pushes a TOKEN-SPACE
snapshot of itself to `homes/main`. The cloud only ever reads this mirror —
it has no path into the house."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from google.cloud import firestore

from app import untrusted
from app.policy import load_policy
from app.stores import HOME_DOC, db
from house import ahead, config, events, family, ha, mailboxes, outbox, scrub, todo


_ADDRESS = re.compile(r"[^\s@]+@[^\s@]+")


def _interesting(entity_id: str, tmap: scrub.TokenMap) -> bool:
    if any(entity_id.startswith(p) for p in config.SNAPSHOT_PREFIXES):
        return True
    if any(entity_id == real for real, _ in tmap.entity_pairs()):
        return True
    return any(k in entity_id for k in config.ENERGY_KEYWORDS)


def _where(state: Any) -> str:
    """A person or a phone is home, away, or at a place with a name. The cloud never gets the name."""
    state = str(state)
    return state if state in ("home", "not_home", "unknown", "unavailable") else "elsewhere"


def _keep_all(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Two ids can become the same one, like "sam_tv" and "sams_tv". Neither may push out the other."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        name, n = key, 2
        while name in out:
            name, n = f"{key}_{n}", n + 1
        out[name] = value
    return out


_FURTHER = "from_a_further_calendar"
_UNSAFE = "An entry that looks unsafe was left out. A person should look at the calendar."
_about_family: dict[tuple[str, family.Rules], bool] = {}     # by the text of an entry, so that the local model is asked once


def _is_family(event: dict[str, Any], rules: family.Rules) -> bool:
    """For a calendar that also holds other things. Raises if the local model gives no answer."""
    text = "\n".join(str(event.get(k) or "") for k in ("summary", "location", "description")).strip()
    if (text, rules) not in _about_family:
        if len(_about_family) > 2000:
            _about_family.clear()
        _about_family[text, rules] = bool(family.why_kept(text, rules))
    return _about_family[text, rules]


def _more_events(now: datetime, private: set[str], known: set[str], tmap: scrub.TokenMap) -> tuple[list[dict[str, Any]], set[str]]:
    """(events, the calendars that were not read, or only partly) of the calendars in the sources
    file besides the main one. Each by itself, so that one that fails does not stop the morning."""
    try:
        sources = mailboxes.load(tmap)
    except Exception as e:  # noqa: BLE001
        print(f"[mirror] the sources file could not be read: {type(e).__name__}")
        return [], {"the sources file"}
    out, unread = [], set()
    for entity, only_family in sources.calendars:
        if entity == config.CALENDAR_ENTITY:
            continue
        if entity in private:       # also a school calendar, or the ahead file cannot be read
            print("[mirror] a further calendar stays in the house, because of the ahead file")
            unread.add(entity)
            continue
        if entity not in known:     # Home Assistant can answer with an empty list for it
            print("[mirror] a further calendar is not in Home Assistant")
            unread.add(entity)
            continue
        try:
            found = ha.get_calendar_events(entity, now.isoformat(), (now + timedelta(hours=48)).isoformat())
        except Exception as e:  # noqa: BLE001
            print(f"[mirror] a further calendar was not read: {type(e).__name__}")
            unread.add(entity)
            continue
        for ev in found:
            try:
                if only_family and not _is_family(ev, sources.rules):
                    continue
            except Exception as e:  # noqa: BLE001
                print(f"[mirror] an entry could not be sorted, so it is left out: {type(e).__name__}")
                unread.add(entity)
                continue
            # What else is written in a mixed calendar stays here.
            out.append({**ev, "description": "" if only_family else ev.get("description"), _FURTHER: entity})
    return out, unread


def _without_doubles(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same entry often stands in two calendars. Two alike in one calendar are two entries."""
    def when(ev: dict[str, Any], end: str) -> str:
        at = ev.get(end) or {}
        try:
            return str(datetime.fromisoformat(at["dateTime"]).astimezone(timezone.utc))
        except (KeyError, ValueError, TypeError):
            return str(at)
    keys = [(" ".join(str(ev.get("summary", "")).lower().split()), when(ev, "start"), when(ev, "end")) for ev in found]
    many = Counter((key, ev.get(_FURTHER)) for key, ev in zip(keys, found, strict=True))
    take: dict[Any, Any] = {}           # from which calendar: the one that has it most often, and of those the first
    for key, source in many:
        if key not in take or many[key, source] > many[key, take[key]]:
            take[key] = source
    notes: dict[Any, Any] = {}          # what only the copy in another calendar says
    for key, ev in zip(keys, found, strict=True):
        notes[key] = notes.get(key) or ev.get("description")
    return [{**ev, "description": ev.get("description") or notes[key]}
            for key, ev in zip(keys, found, strict=True) if take[key] == ev.get(_FURTHER)]


def build_snapshot(needs_calendar: bool = True) -> dict[str, Any]:
    tmap = scrub.load_map(config.TOKEN_MAP_PATH)
    states = ha.get_states()
    private = ahead.stays_home([str(s.get("entity_id", "")) for s in states])
    # The id and name of a calendar can be an email address or a person. Only the main one is mirrored as a device.
    hidden = private | {str(s.get("entity_id", "")) for s in states
                        if str(s.get("entity_id", "")).startswith("calendar.") and s["entity_id"] != config.CALENDAR_ENTITY}

    entities: dict[str, Any] = {}
    presence: dict[str, str] = {}
    energy: dict[str, Any] = {}
    for s in states:
        eid = s.get("entity_id", "")
        if eid in hidden or not _interesting(eid, tmap):
            continue
        attrs = s.get("attributes", {}) or {}
        slim = {
            "state": s.get("state"),
            # A calendar is often called after the address of its account.
            "friendly_name": scrub.scrub_label(_ADDRESS.sub("", str(attrs.get("friendly_name") or "")).strip(), tmap),
        }
        if eid == config.CALENDAR_ENTITY:
            # The only name for it that the cloud knows (config/policy.yaml). Its own can be an address.
            eid, slim["friendly_name"] = "calendar.hearthbeat_family", "Family calendar"
        if eid.startswith(("person.", "device_tracker.")):
            slim["state"] = _where(s.get("state"))
        for extra in ("media_title", "media_content_type", "source"):
            if attrs.get(extra):
                slim[extra] = scrub.scrub_label(attrs[extra], tmap) if isinstance(attrs[extra], str) else attrs[extra]
        if eid.startswith("person."):
            presence[eid] = slim["state"]
        elif any(k in eid for k in config.ENERGY_KEYWORDS):
            energy[eid] = slim["state"]
        else:
            entities[eid] = slim

    # Free-text CONTENT (calendar text, media titles) is exactly the class of
    # data that can carry PII the family map cannot know — it goes through the
    # full deep_scrub (map -> local Gemma -> map), same as school email.
    from house.privacy_gateway import deep_scrub

    def _free_text(s: str) -> str:
        s = (s or "").strip()
        return deep_scrub(s).text if s else ""

    def _start_of(s: str) -> str:
        """Names go first and the cut comes after, so that no half name is left at the end. The
        local model gets no more than it can read, which is far more than what is kept."""
        return scrub.cut(_free_text(s[:2000]), 200)

    for slim in entities.values():
        if slim.get("media_title"):
            slim["media_title"] = _free_text(str(slim["media_title"]))

    now = datetime.now(timezone.utc)
    # Home Assistant answers with an error for a calendar that is not there. That stops the mirror, so
    # that a calendar which is only slow to start does not look like a day without plans.
    skip = config.CALENDAR_ENTITY in private or (
        not needs_calendar and config.CALENDAR_ENTITY not in {s.get("entity_id") for s in states})
    found = [] if skip else ha.get_calendar_events(
        config.CALENDAR_ENTITY, now.isoformat(), (now + timedelta(hours=48)).isoformat())
    more, unread = _more_events(now, private, {str(s.get("entity_id", "")) for s in states}, tmap)


    def _seen(text: str) -> str | None:
        """As people see it. None if something invisible stands between two letters: that could hide a name."""
        seen = untrusted.canonicalize(text)[0]
        return seen if seen == untrusted.canonicalize(text, gap=" ")[0] else None

    def _title(ev: dict[str, Any]) -> str:
        """Anybody can send an invitation, and it can stand in the calendar unasked."""
        title = _seen(str(ev.get("summary") or ""))
        return _UNSAFE if title is None or untrusted.scan(title) or untrusted.has_link(title) else _free_text(title)

    def _notes(ev: dict[str, Any]) -> str:
        written = str(ev.get("description") or "")
        seen = _seen(written)
        notes = untrusted.strip_links(seen or "")
        return "" if untrusted.scan(written) or untrusted.has_link(notes) else _start_of(notes)

    calendar = []
    for ev in _without_doubles([*found, *more]):
        try:
            calendar.append({
                "summary": _title(ev),
                "start": str((ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date", "")),
                "end": str((ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date", "")),
                "description": _notes(ev),
            })
        except Exception as e:  # noqa: BLE001
            if not ev.get(_FURTHER):
                raise               # the main calendar is all or nothing, as before
            print(f"[mirror] an entry of a further calendar is left out: {type(e).__name__}")
            unread.add(ev[_FURTHER])
    if config.CALENDAR_ENTITY in private:
        print("[mirror] the family calendar is also listed as a school calendar, so its events stay in the house")

    snapshot = {
        "entities": entities,
        "presence": presence,
        "energy": energy,
        "calendar": calendar,
        **({"calendars_unread": len(unread)} if unread else {}),
    }
    if todo.is_on():
        try:        # checked by itself, so that one bad item cannot hold back the rest
            to_do = scrub.apply_map(json.dumps(todo.for_cloud(datetime.now().astimezone().date()),
                                               ensure_ascii=False), tmap)[0]
            scrub.assert_clean(to_do, tmap)
            snapshot["to_do"] = json.loads(to_do)
        except Exception as e:  # noqa: BLE001
            print(f"[mirror] to-do list not read: {type(e).__name__}")
    try:
        now_here = datetime.now(load_policy(config.REPO_ROOT / "config" / "policy.yaml").tz)
        if (looking := ahead.for_cloud(now_here)) is not None:
            text = scrub.apply_map(json.dumps(looking, ensure_ascii=False), tmap)[0]
            scrub.assert_clean(text, tmap)
            snapshot["ahead"] = json.loads(text)
    except Exception as e:  # noqa: BLE001
        print(f"[mirror] nothing to look ahead with: {type(e).__name__}")
    # Scrub the WHOLE serialized snapshot (names hide in friendly_names and
    # entity ids too), then hard-verify before it may leave the house.
    # ensure_ascii=False: an escaped non-ASCII name must not dodge the regexes.
    dumped = json.dumps(snapshot, ensure_ascii=False)
    scrubbed, hits = scrub.apply_map(dumped, tmap)
    scrub.assert_clean(scrubbed, tmap)
    clean = json.loads(scrubbed, object_pairs_hook=_keep_all)
    clean["map_hits"] = hits
    return clean


def unknown_people(snap: dict[str, Any], tmap: scrub.TokenMap) -> int:
    """People in Home Assistant whose id kept a name, or part of one, because the list does not know it."""
    known = "|".join(re.escape(pseudonym) for _, pseudonym in tmap.entity_pairs())
    return sum(not re.fullmatch(rf"({known})(_\d+)*", entity) and not re.fullmatch(r"person\.(\[\[[A-Z0-9_]+\]\]|[_\d])+", entity)
               for entity in snap["presence"])


_said = False


def _say_once(strangers: int) -> None:
    global _said
    if not _said:
        outbox.add_note(f"I've stopped updating the plan, because {strangers} of the people in Home Assistant "
                        "are not on my name list, or only partly. Their names could leave the house. "
                        "Please add their full names to the token map.")
        _said = True


def mirror_once() -> None:
    config.refuse_save_only()
    tmap = scrub.load_map_for_upload(config.TOKEN_MAP_PATH)
    snap = build_snapshot()
    if strangers := unknown_people(snap, tmap):
        _say_once(strangers)
        raise scrub.ScrubLeakError(f"{strangers} people in Home Assistant are not on the name list, so nothing is uploaded")
    snap["updated_at"] = firestore.SERVER_TIMESTAMP
    db().document(HOME_DOC).set(snap)
    events.emit(
        "snapshot_mirrored",
        entities=len(snap.get("entities", {})),
        calendar_events=len(snap.get("calendar", [])),
        map_hits=snap.get("map_hits", 0),
    )
    print(
        f"[mirror] {len(snap.get('entities', {}))} entities, "
        f"{len(snap.get('calendar', []))} calendar events, map_hits={snap.get('map_hits')}"
    )


def main() -> None:
    config.refuse_save_only()
    while True:
        try:
            mirror_once()
        except Exception as e:  # noqa: BLE001
            print(f"[mirror] cycle failed: {e}")
        time.sleep(config.MIRROR_SECONDS)


if __name__ == "__main__":
    main()
