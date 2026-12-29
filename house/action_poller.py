"""The action path — the house PULLS, the cloud never pushes.

Every POLL_SECONDS the poller:
  1. claims `pending_actions` with status=approved (Firestore transaction — two
     pollers can't double-fire), REHYDRATES tokens locally, re-validates against
     the same policy file (third enforcement), executes in Home Assistant.
  2. sends the HA companion-app actionable notification for fresh permission
     slips (Approve / Deny buttons on a real phone).
  3. reads the approval helper entity that an additive HA automation fills when
     a notification button is tapped, and flips the slip + action accordingly.

No inbound socket exists anywhere in the house. Whoever breaks into the cloud can
still add actions that the policy allows without asking, like pausing the TV, a calendar
entry or a briefing to the lead with any text, and can ask the lead things. They
cannot answer for the lead, and anything else is refused here."""

from __future__ import annotations

import time
from datetime import date, datetime, timezone

import httpx
from google.cloud import firestore

from app.policy import Policy, load_policy
from app.stores import ACTIONS, SLIPS, db
from house import ahead, briefings, config, events, ha, mail_guard, outbox, scrub, todo, trust
from house.lock import locked

APPROVE_PREFIX = "HEARTH_APPROVE_"
DENY_PREFIX = "HEARTH_DENY_"
MAX_MESSAGE = 600       # what a phone shows in one notification


def _rehydrate_value(value, tmap: scrub.TokenMap):
    """Rehydrate every STRING in the structure individually — never through a
    serialized JSON blob, where a name containing a quote would corrupt parsing."""
    if isinstance(value, str):
        return scrub.rehydrate(value, tmap)
    if isinstance(value, dict):
        return {k: _rehydrate_value(v, tmap) for k, v in value.items()}
    if isinstance(value, list):
        return [_rehydrate_value(v, tmap) for v in value]
    return value


def _rehydrate_action(action: dict, tmap: scrub.TokenMap) -> dict:
    return _rehydrate_value(action, tmap)


def _claim(ref) -> bool:
    tx = db().transaction()

    @firestore.transactional
    def _run(txn) -> bool:
        snap = ref.get(transaction=txn)
        if (snap.to_dict() or {}).get("status") != "approved":
            return False
        txn.update(
            ref,
            {
                "status": "claimed",
                "claimed_by": "house",      # not this computer's name
                "claimed_at": firestore.SERVER_TIMESTAMP,
                "attempts": firestore.Increment(1),
            },
        )
        return True

    return _run(tx)


def _action_of(doc: dict) -> dict:
    """The cloud can write anything here."""
    action = doc.get("action")
    return action if isinstance(action, dict) else {}


def _is_lead(entity, policy: Policy) -> bool:
    """Every message goes to the lead's phone. For anybody else it is only a draft."""
    return entity in (policy.action_spec("send_briefing") or {}).get("allowed_entities", [])


def _policy() -> Policy:
    return load_policy(config.REPO_ROOT / "config" / "policy.yaml")


def _clock(iso, tz) -> str:
    """As the family's own clock says it."""
    try:
        at = datetime.fromisoformat(str(iso))
        return f"{at.astimezone(tz) if at.tzinfo else at:%A %B %d at %H:%M}"
    except ValueError:
        return str(iso)[:40]


def _start_of(text, limit: int = 60) -> str:
    text = str(text or "")
    return text if len(text) <= limit else scrub.cut(text, limit) + "…"


def _what(action: dict) -> str:
    """For the lead, in token form and short."""
    kind = action.get("action_type")
    return {
        "send_briefing": "the morning briefing",
        "notify_family_member": f"the message for {_start_of(action.get('entity'))} (“{_start_of(action.get('message'))}”)",
        "calendar_create_event": f"adding “{_start_of(action.get('title'))}” to the calendar for "
                                 f"{_clock(action.get('start_iso'), _policy().tz)}",
        "media_pause": "pausing the TV",
    }.get(str(kind), str(kind or "something"))


def _own_time(action: dict, now: datetime) -> datetime | None:
    if action.get("action_type") != "calendar_create_event":
        return None
    try:
        start = datetime.fromisoformat(str(action.get("start_iso")))
        start = start if start.tzinfo else start.replace(tzinfo=now.tzinfo)
        start.timestamp()
        return start
    except (ValueError, OverflowError, OSError):
        return None


def _too_old(doc_id: str, doc: dict, now: datetime) -> bool:
    """A plan is for its own day. The machine may have been off for a week, and an approval can be
    tapped days later. Only an action with its own time, still ahead, may come late."""
    if (start := _own_time(_action_of(doc), now)) and start > now:
        return False
    if (asked := outbox.asked_on(doc_id)) and asked != now.date().isoformat():
        return True                     # whatever day the cloud says that the plan is from
    try:
        day = date.fromisoformat(str(doc.get("run_id", ""))[:10])
    except ValueError:                  # a run that was named by hand
        made = doc.get("created_at")
        day = made.astimezone(now.tzinfo).date() if hasattr(made, "astimezone") else None
    return day != now.date()


def _done(doc_id: str) -> None:
    db().collection(ACTIONS).document(doc_id).update(
        {"status": "done", "finished_at": firestore.SERVER_TIMESTAMP, "result": "ok"}
    )


def _execute(doc_id: str, doc: dict, tmap: scrub.TokenMap, stop_heard: bool = False) -> None:
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    action_tok = _action_of(doc)
    atype_tok = str(action_tok.get("action_type", ""))
    spec = policy.action_spec(atype_tok) or {}
    # Derive sensitivity locally from the action + policy too — a compromised
    # cloud must not bypass the permission-slip gate by clearing doc["sensitive"].
    is_sensitive = (
        bool(doc.get("sensitive"))
        or bool(action_tok.get("sensitive"))
        or (action_tok.get("entity") in spec.get("sensitive_targets", []))
    )
    human_approved = trusted = False
    now = datetime.now(policy.tz)
    before = outbox.state(doc_id)
    if before == outbox.SENT:           # the cloud never heard that it went out
        _family_too(doc_id, doc, tmap, now)
        _done(doc_id)
        return
    if before == outbox.UNSURE:         # nor that this may have
        _family_too(doc_id, doc, tmap, now)
        _not_confirmed(doc_id)
        return
    if before == outbox.GAVE_UP:        # the lead was told that nothing went out, so nothing does
        db().collection(ACTIONS).document(doc_id).update({"status": "failed", "result": "gave_up"})
        return
    if before == outbox.SENDING:        # this program stopped halfway
        _unsure(doc_id, doc, tmap, now)
        return
    # Something was meant to happen, so the lead hears it if it does not.
    counted_on = before == outbox.WAITING or (is_sensitive and outbox.was_shown(doc_id, action_tok))
    if _too_old(doc_id, doc, now):
        _refuse(doc_id, action_tok, ["too_old"], counted_on)
        return
    if is_sensitive:
        # The house trusts the PERMISSION SLIP, not a cloud-writable status
        # field: a sensitive action executes only if its slip was decided by a
        # known consent channel. (Threat model: compromised cloud must not be
        # able to fabricate human approval.)
        slip = db().collection(SLIPS).document(doc_id).get().to_dict() or {}
        trusted = slip.get("status") == "approved" and slip.get("decided_via") == "earned_trust"
        if trusted and trust.was_sent(doc_id):
            # Requeued after a crash. It went out, or may have, and the lead is told.
            db().collection(ACTIONS).document(doc_id).update({"status": "done", "result": "ok"})
            return
        if trusted and not (stop_heard and trust.allows(doc, policy, tmap, now)):
            # The slip only claims trust. The house's own file says no, so ask.
            _ask_after_all(doc_id)
            return
        via = slip.get("decided_via")
        if not trusted and (slip.get("status") != "approved" or via not in (
            "ha_mobile", "console", *(["judge_auto"] if config.SIMULATED else []),
        )):
            db().collection(ACTIONS).document(doc_id).update(
                {"status": "refused_by_house", "result": "slip_not_verified"}
            )
            events.emit("action_refused_by_house", action_id=doc_id,
                        rules=["slip_not_verified"])
            return
        if (via == "ha_mobile" and not outbox.said_yes(doc_id, action_tok)
                or via == "console" and not (config.ACCEPT_WEB_APPROVAL or config.SIMULATED)):
            # The cloud can write "approved" too. A yes counts if this house saw the tap itself,
            # and only for what was on the phone, word for word.
            _ask_after_all(doc_id)
            return
        human_approved = not trusted
    violations = policy.check_action(action_tok, now=now, human_approved=human_approved)
    if violations:
        _refuse(doc_id, action_tok, violations, counted_on)
        return

    a = _rehydrate_action(action_tok, tmap)   # tokens -> real, ONLY here, in-house
    atype = a.get("action_type")
    # Derive HA domain/service from local policy, never from cloud-writable doc fields.
    domain = str(spec.get("ha_domain", ""))
    service = str(spec.get("ha_service", ""))

    message = str(a.get("message") or "")
    if is_sensitive and len(message) > MAX_MESSAGE:
        _refuse(doc_id, action_tok, ["message_too_long"], counted_on)
        return
    if trusted:
        try:
            trust.mark_sending(doc_id, action_tok, policy, now)
        except (OSError, ValueError, KeyError) as e:
            print(f"[poller] cannot send without asking: {type(e).__name__}")
            _ask_after_all(doc_id)
            return
    outbox.starting(doc_id, now, _own_time(action_tok, now))   # raises if it cannot be written, and then nothing goes out
    if atype == "media_pause":
        ha.call_service(domain, service, {"entity_id": a["entity"]})
    elif atype == "calendar_create_event":
        ha.call_service(
            domain,
            service,
            {
                "entity_id": config.CALENDAR_ENTITY,
                "summary": a.get("title", "[hearthbeat]"),
                "start_date_time": a.get("start_iso"),
                "end_date_time": a.get("end_iso"),
                "description": a.get("why", ""),
            },
        )
    elif atype in ("notify_family_member", "send_briefing"):
        # Written by the house, not the model.
        notice, told, extra = "", [], {}
        title = "hearthbeat · morning briefing" if atype == "send_briefing" else f"hearthbeat → {a.get('entity')}"
        if atype != "send_briefing" and not _is_lead(action_tok.get("entity"), policy):
            title = f"hearthbeat · draft for {a.get('entity')}"
            notice = f"This was not sent to {a.get('entity')}. Please forward it yourself."
        if atype == "send_briefing":
            if done_buttons := _update_to_do_list(doc, tmap, now):
                extra = {"data": {"actions": done_buttons}}
            try:
                notice, told = mail_guard.held_notice()
            except OSError as e:        # an unreadable folder must not stop the briefing
                print(f"[poller] held-mail notice failed: {e}")
        notice = f"\n\n{notice}" if notice else ""
        room = MAX_MESSAGE - len(notice)
        if not is_sensitive and len(message) > room:        # an approved one goes out whole
            message = f"{message[:room - 1]}…"
        ha.call_service("notify", config.NOTIFY_SERVICE, {
            "title": title,
            "message": message + notice,
            **extra,
        })
        outbox.sent(doc_id, now)        # first of all, because the rest can fail
        try:
            mail_guard.mark_told(told)
        except OSError as e:            # then they are mentioned once more
            print(f"[poller] held mail not marked as told: {type(e).__name__}")
    else:  # policy already refused unknown types; belt and suspenders
        raise ValueError(f"no executor for action_type {atype!r}")

    outbox.sent(doc_id, now)            # before the cloud update, which can fail
    _family_too(doc_id, doc, tmap, now, list_is_new=True)
    if trusted:
        trust.mark_sent(doc_id)
        _report_trusted(tmap)
    _done(doc_id)
    events.emit("action_executed", action_id=doc_id, action_type=str(atype))
    print(f"[poller] executed {doc_id} ({atype})")


_WHY_NOT = {"too_old": "it is from an earlier day", "quiet_hours": "quiet hours have started",
            "message_too_long": "it is too long for a phone"}


def _refuse(doc_id: str, action: dict, rules: list[str], tell: bool) -> None:
    outbox.no_yes(doc_id, datetime.now(timezone.utc))
    if tell:                            # first, because this is not looked at again
        why = _WHY_NOT.get(rules[0], "my rules don't allow it")
        outbox.add_note(f"I didn't go ahead with {_what(action)}, because {why}. Nothing was sent.")
    db().collection(ACTIONS).document(doc_id).update({"status": "refused_by_house", "result": ",".join(rules)})
    events.emit("action_refused_by_house", action_id=doc_id, rules=rules)


def _surely_not_sent(e: Exception, action_type: str = "") -> bool:
    """Home Assistant could not be reached, or it said no. After a timeout it may have done it."""
    if isinstance(e, httpx.HTTPStatusError):
        # 500 is an error on the way. For a phone that means it did not arrive, but an event may be there.
        return e.response.status_code != 504 and not (
            action_type == "calendar_create_event" and e.response.status_code >= 500)
    return isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol))


def _why(e: Exception) -> str:
    """For the cloud. The message itself holds the address at home and the name of a phone."""
    return f"{type(e).__name__} {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__


def _unsure(doc_id: str, doc: dict, tmap: scrub.TokenMap, now: datetime) -> None:
    """It may have gone out. Not again by itself, but the lead hears about it."""
    action = _action_of(doc)
    if action.get("action_type") == "send_briefing" and not _too_old(doc_id, doc, now):
        # A repeat does no harm here, and a missing one does.
        note = (f"I'm not sure this morning's briefing reached you, so here it is again.\n\n"
                f"{_start_of(action.get('message'), MAX_MESSAGE)}")
    else:
        note = (f"I'm not sure about {_what(action)}. I was interrupted while I was at it, so I "
                "won't do it again by myself. Please check.")
    outbox.unsure(doc_id, now, note)
    _family_too(doc_id, doc, tmap, now)
    _not_confirmed(doc_id)


def _not_confirmed(doc_id: str) -> None:
    db().collection(ACTIONS).document(doc_id).update({"status": "unsure", "result": "not_confirmed"})


def _family_too(doc_id: str, doc: dict, tmap: scrub.TokenMap, now: datetime, list_is_new: bool = False) -> None:
    """The others get their briefing once, also if the lead's did not arrive."""
    if _action_of(doc).get("action_type") != "send_briefing" or not outbox.family_next(doc_id, now):
        return
    if not list_is_new:
        _update_to_do_list(doc, tmap, now)
    briefings.deliver(doc, _policy(), tmap)


def _run(ref, doc_id: str, tmap: scrub.TokenMap, stop_heard: bool) -> None:
    """One claimed action, and what to do if it goes wrong."""
    doc: dict = {}
    try:
        doc = ref.get().to_dict() or {}
        _execute(doc_id, doc, tmap, stop_heard)
        return
    except Exception as e:  # noqa: BLE001
        error = e
    print(f"[poller] {doc_id}: {_why(error)}")
    now, kind = datetime.now(_policy().tz), str(_action_of(doc).get("action_type"))
    before = outbox.state(doc_id)
    # Done, or halfway and unreadable just now. Either way it is looked at again when the claim runs out.
    if before in (outbox.SENT, outbox.UNSURE, outbox.GAVE_UP) or (before == outbox.SENDING and not doc):
        return
    if trust.was_sent(doc_id):          # its own report says that it may have gone out
        ref.update({"status": "failed", "result": _why(error)})
    elif before == outbox.SENDING and not _surely_not_sent(error, kind):
        _unsure(doc_id, doc, tmap, now)
    elif outbox.not_sent(doc_id, now):
        ref.update({"status": "approved", "claimed_by": "", "result": _why(error)})
        return
    else:
        outbox.gave_up(doc_id, now, f"I gave up on {_what(_action_of(doc))}. I tried for an hour and it failed "
                                    "each time, so nothing went out.")
        _family_too(doc_id, doc, tmap, now)
        ref.update({"status": "failed", "result": _why(error)})
    events.emit("action_failed", action_id=doc_id, error=_why(error))


def _tell_lead(tmap: scrub.TokenMap) -> None:
    """What went wrong. Tried again every cycle until it arrives."""
    policy = _policy()
    now = datetime.now(policy.tz)
    if policy.in_quiet_hours(now):
        return
    for note in outbox.notes(now):
        # Saved as told before it is, so that a disk that fills up does not repeat it every cycle.
        outbox.told(note, now, arrived=False)
        try:
            ha.call_service("notify", config.NOTIFY_SERVICE,
                            {"title": "hearthbeat", "message": scrub.rehydrate(note, tmap)})
        except httpx.HTTPError as e:
            if _surely_not_sent(e):
                outbox.not_told(note)
                return
        else:
            outbox.told(note, now)


def _update_to_do_list(doc: dict, tmap: scrub.TokenMap, now: datetime) -> list[dict[str, str]]:
    """New things to do go on the list, and what is done leaves today's facts.
    Returns the Done buttons. The briefing goes out whatever happens here."""
    today = now.date()
    if not todo.is_on() or not briefings.is_todays(str(doc.get("run_id", "")), today):
        return []
    try:
        doc["items"] = todo.without_done(doc.get("items"), tmap, today)
        try:
            events.emit("to_do_updated", added=todo.add_new(doc["items"], tmap, today))
        except Exception as e:  # noqa: BLE001
            print(f"[poller] nothing new on the to-do list: {type(e).__name__}")
        return todo.buttons(tmap, today)
    except Exception as e:  # noqa: BLE001
        print(f"[poller] to-do list not updated: {type(e).__name__}")
        return []


def _ask_after_all(doc_id: str) -> None:
    outbox.asked(doc_id, datetime.now(timezone.utc), arrived=False)
    db().collection(SLIPS).document(doc_id).update(
        {"status": "pending", "decided_via": "", "ask_lead": True})     # or it could go round forever
    db().collection(ACTIONS).document(doc_id).update({"status": "awaiting_approval"})


def _report_trusted(tmap: scrub.TokenMap) -> None:
    """Tell the lead what went out without asking. Tried again every cycle until
    it arrives, and nothing else goes out that way before it has. Never raises."""
    try:
        for kind, message in trust.reports():
            ha.call_service("notify", config.NOTIFY_SERVICE, _rehydrate_value(message, tmap))
            trust.reported(kind)
    except Exception as e:  # noqa: BLE001
        print(f"[poller] a report is still waiting: {type(e).__name__}")


def _notify_slips(tmap: scrub.TokenMap, stop_heard: bool = False) -> None:
    policy = _policy()
    for snap in db().collection(SLIPS).where("status", "==", "pending").get():
        s = snap.to_dict() or {}
        try:
            action = db().collection(ACTIONS).document(snap.id).get().to_dict() or {}
            now = datetime.now(policy.tz)
            if _too_old(snap.id, action, now):
                _expire(snap.id)
                continue
            # What would go out, from the action itself and never cut: a yes is only for what was shown.
            wanted = _action_of(action)
            message = scrub.rehydrate(str(wanted.get("message") or ""), tmap)
            question = _question(wanted, message, policy, tmap)
            if len(message) > MAX_MESSAGE or len(question) > MAX_MESSAGE + 150:
                outbox.add_note(f"I didn't ask about {_what(wanted)}, because it is too long to check on a phone. Nothing was sent.")
                _expire(snap.id, "message_too_long")
                continue
            if stop_heard and not s.get("ask_lead") and trust.allows(action, policy, tmap, now):
                _decide(snap.id, True, "earned_trust")
                continue
            if outbox.may_ask(snap.id, wanted, now):
                # The buttons belong to this wording. One on an older notification does nothing.
                outbox.asking(snap.id, wanted, now)     # first: a yes counts for nothing without it
                button = f"{snap.id}~{outbox.digest(wanted)[:32]}"     # shorter ones can be made to match
                try:
                    ha.call_service("notify", config.NOTIFY_SERVICE, {
                        "title": "hearthbeat · permission slip",
                        "message": question,
                        "data": {
                            "actions": [
                                {"action": f"{APPROVE_PREFIX}{button}", "title": "Approve"},
                                {"action": f"{DENY_PREFIX}{button}", "title": "Deny"},
                            ]
                        },
                    })
                except httpx.HTTPError as e:
                    if _surely_not_sent(e):
                        outbox.asked(snap.id, now, arrived=False)
                    raise
                outbox.asked(snap.id, now, arrived=True)
            elif not outbox.arrived(snap.id):
                continue                # it may be on the phone, so wait before asking again
            if not _mark_notified(snap.reference):
                continue
            events.emit("slip_notified", slip_id=snap.id, target=str(s.get("target")))
            print(f"[poller] permission slip sent to phone: {snap.id}")
        except outbox.Broken:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[poller] slip notify failed {snap.id}: {_why(e)}")


def _question(action: dict, message: str, policy: Policy, tmap: scrub.TokenMap) -> str:
    if action.get("action_type") == "calendar_create_event":        # everything that ends up in it
        return scrub.rehydrate(
            f"Add this to the calendar?\n\n“{action.get('title')}”\nFrom {_clock(action.get('start_iso'), policy.tz)}\n"
            f"To {_clock(action.get('end_iso'), policy.tz)}\nNote: “{action.get('why') or ''}”", tmap)
    if action.get("action_type") != "notify_family_member":
        return f"Should I go ahead with {scrub.rehydrate(_what(action), tmap)}?" + (f"\n\n“{message}”" if message else "")
    who = scrub.rehydrate(str(action.get("entity")), tmap)
    if _is_lead(action.get("entity"), policy):
        return f"Message for you: “{message}”"
    return f"Draft for {who}: “{message}”\n\nI can't message {who}. If you approve, you get it back to forward."


def _mark_notified(ref) -> bool:
    """Not if somebody answered on the web while the question went to the phone."""
    @firestore.transactional
    def _run(tx) -> bool:
        if (ref.get(transaction=tx).to_dict() or {}).get("status") != "pending":
            return False
        tx.update(ref, {"status": "notified", "notified_at": firestore.SERVER_TIMESTAMP})
        return True

    return _run(db().transaction())


def _expire(slip_id: str, why: str = "too_old") -> None:
    outbox.no_yes(slip_id, datetime.now(timezone.utc))
    batch = db().batch()
    batch.update(db().collection(SLIPS).document(slip_id), {"status": "expired"})
    batch.update(db().collection(ACTIONS).document(slip_id), {"status": "refused_by_house", "result": why})
    batch.commit()
    events.emit("slip_expired", slip_id=slip_id, why=why)


def _decide(slip_id: str, approved: bool, via: str) -> None:
    slip_ref = db().collection(SLIPS).document(slip_id)
    s = slip_ref.get().to_dict() or {}
    # The slip and its action have the same id. The one written in the slip could point to another action.
    action_id, tapped = slip_id, via == "ha_mobile"
    if tapped and not approved:
        outbox.no_yes(action_id, datetime.now(timezone.utc))
    if s.get("status") == "approved" and tapped and (not approved or s.get("decided_via") == "console"):
        if outbox.state(action_id) not in ("", outbox.WAITING):
            if not approved and outbox.state(action_id) in (outbox.SENT, outbox.UNSURE):
                action = db().collection(ACTIONS).document(action_id).get().to_dict() or {}
                had = "had" if outbox.state(action_id) == outbox.SENT else "may have"
                outbox.add_note(f"Your No to {_what(_action_of(action))} came too late. It {had} already gone out.")
            return                      # else nothing went out yet, so the newest tap counts
    elif not s or s.get("status") in ("approved", "denied", "done", "expired"):
        return
    if approved:
        action = db().collection(ACTIONS).document(action_id).get().to_dict() or {}
        if _too_old(action_id, action, datetime.now(_policy().tz)):
            outbox.add_note(f"You approved {_what(_action_of(action))}, but it is from an earlier day. "
                            "That one is too old, so nothing was sent.")
            _expire(slip_id)
            return
        if tapped:                      # kept at home, because anyone in the cloud could write it there
            outbox.yes(action_id, datetime.now(timezone.utc))
    status = "approved" if approved else "denied"
    batch = db().batch()                # both or neither, or the message is stranded
    batch.update(slip_ref, {"status": status, "decided_at": firestore.SERVER_TIMESTAMP, "decided_via": via})
    batch.update(db().collection(ACTIONS).document(action_id), {"status": status})
    batch.commit()
    events.emit("slip_decided", slip_id=slip_id, decision=status, via=via)
    print(f"[poller] slip {slip_id}: {status} via {via}")
    if tapped:                          # only a tap the house itself saw earns trust
        _count_towards_trust(s, approved)


def _count_towards_trust(slip: dict, approved: bool) -> None:
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    kind = trust.record(slip, approved, policy, datetime.now(policy.tz))
    if kind is None:
        return
    tmap = scrub.load_map(config.TOKEN_MAP_PATH)
    try:
        ha.call_service("notify", config.NOTIFY_SERVICE,
                        _rehydrate_value(trust.offer_message(kind, policy), tmap))
    except (httpx.ConnectError, httpx.ConnectTimeout):
        trust.not_offered(kind)         # it surely never arrived. Any other error may have.
        raise
    events.emit("trust_offered", kind=kind)


def _answer_about_trust(tap: str) -> None:
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    said = trust.answer(tap, policy, datetime.now(policy.tz))
    if said is None:
        return
    ha.call_service("notify", config.NOTIFY_SERVICE, {
        "title": "hearthbeat", "message": scrub.rehydrate(said, scrub.load_map(config.TOKEN_MAP_PATH))})
    events.emit("trust_answered", answer=tap.rpartition("_")[0])


def _answer_about_to_do(tap: str) -> None:
    try:
        said = todo.answer(tap, scrub.load_map(config.TOKEN_MAP_PATH)) if todo.is_on() else None
    except Exception as e:  # noqa: BLE001   (trying again would block the taps behind it)
        print(f"[poller] to-do tap failed: {type(e).__name__}")
        said = {"title": "hearthbeat", "message": "I couldn't change that. Please cross it out on the list itself."}
    if said:
        try:
            ha.call_service("notify", config.NOTIFY_SERVICE, said)
        except httpx.HTTPError as e:                    # done is done, so do not do it again
            print(f"[poller] could not confirm a to-do tap: {type(e).__name__}")


def _old_button(slip_id: str) -> None:
    """A yes to an earlier wording. If the house no longer knows what it asked, it asks again."""
    slip = db().collection(SLIPS).document(slip_id).get().to_dict() or {}
    if slip.get("status") not in ("pending", "notified"):
        return
    if slip["status"] == "notified" and not outbox.arrived(slip_id):
        _ask_after_all(slip_id)
    outbox.add_note("That button was on an older question, so I did nothing. Please answer the newest one.")


def _check_approval_helper() -> bool:
    """Act on taps, and clear any that mean nothing here, because the next one
    waits behind it. True only if the helper works and is empty."""
    # Drain up to 3 taps per cycle — the helper is a single slot, so clear and
    # re-read in case two notifications were answered inside one poll window.
    for _ in range(3):
        state = ha.get_state(config.APPROVAL_HELPER)
        if not state:
            return False
        value = str(state.get("state", ""))
        if value.startswith((APPROVE_PREFIX, DENY_PREFIX)):
            yes = value.startswith(APPROVE_PREFIX)
            slip_id, _, seen = value.removeprefix(APPROVE_PREFIX if yes else DENY_PREFIX).partition("~")
            if yes and not outbox.is_latest(slip_id, seen):
                _old_button(slip_id)
            else:
                _decide(slip_id, yes, "ha_mobile")
        elif value.startswith((trust.YES, trust.NO, trust.STOP)):
            _answer_about_trust(value)
        elif value.startswith((todo.DONE, todo.UNDO)):
            _answer_about_to_do(value)
        elif not value.startswith("HEARTH_"):
            return value in ("", "unknown")     # empty and working, unlike "unavailable"
        ha.call_service(
            "input_text", "set_value", {"entity_id": config.APPROVAL_HELPER, "value": ""}
        )
    return False                        # there may be more taps waiting behind these


def _requeue_stale_claims() -> None:
    """A poller that died between claim and completion must not strand the
    action in status=claimed forever."""
    now = datetime.now(timezone.utc)
    for snap in db().collection(ACTIONS).where("status", "==", "claimed").get():
        at = (snap.to_dict() or {}).get("claimed_at")
        if at and (now - at).total_seconds() > 600:
            snap.reference.update({"status": "approved", "claimed_by": ""})
            events.emit("action_requeued_stale_claim", action_id=snap.id)


def _judge_auto_approve() -> None:
    """Judge mode has no phone: slips auto-approve after a visible delay,
    honestly labeled decided_via=judge_auto."""
    now = datetime.now(timezone.utc)
    for snap in db().collection(SLIPS).where("status", "==", "notified").get():
        s = snap.to_dict() or {}
        at = s.get("notified_at")
        if at and (now - at).total_seconds() > config.JUDGE_AUTO_APPROVE_SECONDS:
            _decide(snap.id, True, "judge_auto")


HELD_MAIL_WAIT_S = 24 * 3600


def _tell_about_held_mail() -> None:
    """Held mail rides on the morning briefing. If a day passes with no briefing
    delivered, it gets its own notification, outside quiet hours."""
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    if policy.in_quiet_hours(datetime.now(policy.tz)):
        return
    notice, files = mail_guard.held_notice(older_than_s=HELD_MAIL_WAIT_S)
    if notice:
        ha.call_service("notify", config.NOTIFY_SERVICE,
                        {"title": "hearthbeat · school mail", "message": notice})
        mail_guard.mark_told(files)


def _look_ahead(tmap: scrub.TokenMap) -> None:
    outcome = ahead.tonight(load_policy(config.REPO_ROOT / "config" / "policy.yaml"), tmap)
    if outcome in ("sent", "nothing_to_say"):
        print(f"[ahead] tomorrow: {outcome}")


def cycle() -> None:
    """One round. A second poller on this machine waits its turn, so it can
    neither count a tap twice nor clear one that it has not read."""
    config.refuse_save_only()
    with locked(config.POLLER_LOCK):
        _cycle()


_said_broken = False


def _outbox_is_broken(e: outbox.Broken) -> None:
    """Said once each time that it breaks, and not at night."""
    global _said_broken
    print(f"[poller] nothing is sent, because {config.OUTBOX_PATH.name} does not work: {e}")
    policy = _policy()
    if _said_broken or policy.in_quiet_hours(datetime.now(policy.tz)):
        return
    _said_broken = True                 # before it is, or a slow answer would repeat it every cycle
    try:
        ha.call_service("notify", config.NOTIFY_SERVICE, {"title": "hearthbeat", "message":
                        "I can't use my own list of what I already sent, so I've stopped sending. "
                        f"The file is {config.OUTBOX_PATH.name} on the house machine."})
    except httpx.HTTPError as error:
        _said_broken = not _surely_not_sent(error)


def _cycle() -> None:
    # First, and on its own: it needs only local files and Home Assistant, so a
    # cloud outage (which also stops briefings) must not stop it.
    try:
        _tell_about_held_mail()
    except Exception as e:  # noqa: BLE001
        print(f"[poller] held-mail notice failed: {e}")
    tmap = scrub.load_map(config.TOKEN_MAP_PATH)
    # Taps before sends: "Ask me again" must win over a message that is ready to go.
    stop_heard = False
    try:
        stop_heard = _check_approval_helper()
    except Exception as e:  # noqa: BLE001
        print(f"[poller] approval helper read failed: {e}")
    try:                                # after the taps, so that it knows what was just done
        _look_ahead(tmap)
    except Exception as e:  # noqa: BLE001
        print(f"[poller] evening message failed: {type(e).__name__} {e if isinstance(e, ValueError) else ''}")
    _report_trusted(tmap)
    global _said_broken
    try:
        _tell_lead(tmap)                # needs no cloud
        for snap in db().collection(ACTIONS).where("status", "==", "approved").get():
            if outbox.ready(snap.id, datetime.now(timezone.utc)) and _claim(snap.reference):
                _run(snap.reference, snap.id, tmap, stop_heard)
        try:
            _notify_slips(tmap, stop_heard)
        except outbox.Broken:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[poller] slips not read: {_why(e)}")
        _said_broken = False
    except outbox.Broken as e:          # without it nothing can go out safely
        _outbox_is_broken(e)
        return
    try:
        _requeue_stale_claims()
    except Exception as e:  # noqa: BLE001
        print(f"[poller] stale-claim requeue failed: {e}")
    if config.SIMULATED:
        _judge_auto_approve()


def main() -> None:
    config.refuse_save_only()
    config.need_home_assistant()
    print(f"[poller] every {config.POLL_SECONDS}s against {config.HA_URL}, messages are "
          f"{'saved' if config.SAVE_ONLY else 'SENT'}")
    while True:
        try:
            cycle()
        except Exception as e:  # noqa: BLE001
            print(f"[poller] cycle failed: {e}")
        time.sleep(config.POLL_SECONDS)


if __name__ == "__main__":
    main()
