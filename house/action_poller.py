"""The action path — the house PULLS, the cloud never pushes.

Every POLL_SECONDS the poller:
  1. claims `pending_actions` with status=approved (Firestore transaction — two
     pollers can't double-fire), REHYDRATES tokens locally, re-validates against
     the same policy file (third enforcement), executes in Home Assistant.
  2. sends the HA companion-app actionable notification for fresh permission
     slips (Approve / Deny buttons on a real phone).
  3. reads the approval helper entity that an additive HA automation fills when
     a notification button is tapped, and flips the slip + action accordingly.

No inbound socket exists anywhere in the house. Compromise the cloud and the
worst you can do is add an action the whitelist refuses."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import httpx
from google.cloud import firestore

from app.policy import load_policy
from app.stores import ACTIONS, SLIPS, db
from house import ahead, briefings, config, events, ha, mail_guard, scrub, todo, trust
from house.lock import locked

APPROVE_PREFIX = "HEARTH_APPROVE_"
DENY_PREFIX = "HEARTH_DENY_"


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
                "claimed_by": config.HOSTNAME,
                "claimed_at": firestore.SERVER_TIMESTAMP,
                "attempts": firestore.Increment(1),
            },
        )
        return True

    return _run(tx)


def _execute(doc_id: str, doc: dict, tmap: scrub.TokenMap, stop_heard: bool = False) -> None:
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    raw_action = doc.get("action")
    action_tok = raw_action if isinstance(raw_action, dict) else {}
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
        if not trusted and (slip.get("status") != "approved" or slip.get("decided_via") not in (
            "ha_mobile", "console", "judge_auto",
        )):
            db().collection(ACTIONS).document(doc_id).update(
                {"status": "refused_by_house", "result": "slip_not_verified"}
            )
            events.emit("action_refused_by_house", action_id=doc_id,
                        rules=["slip_not_verified"])
            return
        human_approved = not trusted
    violations = policy.check_action(action_tok, now=now, human_approved=human_approved)
    if violations:
        db().collection(ACTIONS).document(doc_id).update(
            {"status": "refused_by_house", "result": ",".join(violations)}
        )
        events.emit("action_refused_by_house", action_id=doc_id, rules=violations)
        return

    a = _rehydrate_action(action_tok, tmap)   # tokens -> real, ONLY here, in-house
    atype = a.get("action_type")
    # Derive HA domain/service from local policy, never from cloud-writable doc fields.
    domain = str(spec.get("ha_domain", ""))
    service = str(spec.get("ha_service", ""))

    if trusted:
        try:
            trust.mark_sending(doc_id, action_tok, policy, now)
        except (OSError, ValueError, KeyError) as e:
            print(f"[poller] cannot send without asking: {type(e).__name__}")
            _ask_after_all(doc_id)
            return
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
        title = (
            "hearthbeat · morning briefing"
            if atype == "send_briefing"
            else f"hearthbeat → {a.get('entity')}"
        )
        # Written by the house, not the model.
        notice, told, extra = "", [], {}
        if atype == "send_briefing":
            if done_buttons := _update_to_do_list(doc, tmap, now):
                extra = {"data": {"actions": done_buttons}}
            try:
                notice, told = mail_guard.held_notice()
            except OSError as e:        # an unreadable folder must not stop the briefing
                print(f"[poller] held-mail notice failed: {e}")
        notice = f"\n\n{notice}" if notice else ""
        ha.call_service("notify", config.NOTIFY_SERVICE, {
            "title": title,
            "message": a.get("message", "")[: 600 - len(notice)] + notice,
            **extra,
        })
        mail_guard.mark_told(told)
    else:  # policy already refused unknown types; belt and suspenders
        raise ValueError(f"no executor for action_type {atype!r}")

    if trusted:                         # before the cloud update, which can fail
        trust.mark_sent(doc_id)
        _report_trusted(tmap)
    db().collection(ACTIONS).document(doc_id).update(
        {"status": "done", "finished_at": firestore.SERVER_TIMESTAMP, "result": "ok"}
    )
    events.emit("action_executed", action_id=doc_id, action_type=str(atype))
    print(f"[poller] executed {doc_id} ({atype})")
    if atype == "send_briefing":        # last, so a retry never repeats the family's
        briefings.deliver(doc, policy, tmap)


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
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    for snap in db().collection(SLIPS).where("status", "==", "pending").get():
        s = snap.to_dict() or {}
        message = scrub.rehydrate(str(s.get("message", "")), tmap)
        target = scrub.rehydrate(str(s.get("target", "")), tmap)
        try:
            action = db().collection(ACTIONS).document(snap.id).get().to_dict() or {}
            if stop_heard and not s.get("ask_lead") and trust.allows(action, policy, tmap, datetime.now(policy.tz)):
                _decide(snap.id, True, "earned_trust")
                continue
            ha.call_service("notify", config.NOTIFY_SERVICE, {
                "title": "hearthbeat · permission slip",
                "message": f"Send to {target}: “{message[:200]}”",
                "data": {
                    "actions": [
                        {"action": f"{APPROVE_PREFIX}{snap.id}", "title": "Approve"},
                        {"action": f"{DENY_PREFIX}{snap.id}", "title": "Deny"},
                    ]
                },
            })
            snap.reference.update(
                {"status": "notified", "notified_at": firestore.SERVER_TIMESTAMP}
            )
            events.emit("slip_notified", slip_id=snap.id, target=str(s.get("target")))
            print(f"[poller] permission slip sent to phone: {snap.id}")
        except Exception as e:  # noqa: BLE001
            print(f"[poller] slip notify failed {snap.id}: {e}")


def _decide(slip_id: str, approved: bool, via: str) -> None:
    slip_ref = db().collection(SLIPS).document(slip_id)
    s = slip_ref.get().to_dict() or {}
    if not s or s.get("status") in ("approved", "denied", "done"):
        return
    status = "approved" if approved else "denied"
    batch = db().batch()                # both or neither, or the message is stranded
    batch.update(slip_ref, {"status": status, "decided_at": firestore.SERVER_TIMESTAMP, "decided_via": via})
    batch.update(db().collection(ACTIONS).document(s["action_id"]), {"status": status})
    batch.commit()
    events.emit("slip_decided", slip_id=slip_id, decision=status, via=via)
    print(f"[poller] slip {slip_id}: {status} via {via}")
    if via == "ha_mobile":              # only a tap the house itself saw earns trust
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
        if value.startswith(APPROVE_PREFIX):
            _decide(value.removeprefix(APPROVE_PREFIX), True, "ha_mobile")
        elif value.startswith(DENY_PREFIX):
            _decide(value.removeprefix(DENY_PREFIX), False, "ha_mobile")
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
    for snap in db().collection(ACTIONS).where("status", "==", "approved").get():
        if _claim(snap.reference):
            try:
                _execute(snap.id, snap.reference.get().to_dict() or {}, tmap, stop_heard)
            except Exception as e:  # noqa: BLE001
                snap.reference.update({"status": "failed", "result": str(e)[:300]})
                events.emit("action_failed", action_id=snap.id, error=str(e)[:200])
                print(f"[poller] {snap.id} failed: {e}")
    try:
        _notify_slips(tmap, stop_heard)
    except Exception as e:  # noqa: BLE001
        print(f"[poller] slips not read: {e}")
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
