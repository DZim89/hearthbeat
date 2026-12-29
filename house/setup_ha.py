"""One-shot HA wiring after the two 30-second UI acts (Local Calendar +
input_text helper exist). Idempotent; everything additive and reversible.

    python -m house.setup_ha            # verify + install bridge
    python -m house.setup_ha --demo     # also two made-up events for tomorrow
    python -m house.setup_ha --verify   # checks only
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta

from house import config, ha

AUTOMATION_ID = "hearthbeat_approval_bridge"
AUTOMATION = {
    "alias": "hearthbeat approval bridge",
    "description": "Copies tapped hearthbeat notification actions into the helper the poller polls.",
    "mode": "queued",
    "max": 50,
    "triggers": [{"trigger": "event", "event_type": "mobile_app_notification_action"}],
    "conditions": [
        {
            "condition": "template",
            "value_template": "{{ trigger.event.data.action.startswith('HEARTH_') }}",
        }
    ],
    "actions": [
        # The helper holds one tap. Wait until the poller has taken the last one,
        # however long it was away, or a second tap would wipe out a "no".
        {
            "wait_template": f"{{{{ states('{config.APPROVAL_HELPER}') in ['', 'unknown'] }}}}",
        },
        {
            "action": "input_text.set_value",
            "target": {"entity_id": config.APPROVAL_HELPER},
            "data": {"value": "{{ trigger.event.data.action }}"},
        }
    ],
}


def verify() -> bool:
    ok = True
    for eid, label in [
        (config.CALENDAR_ENTITY, "Local Calendar (add it by hand in Home Assistant)"),
        (config.APPROVAL_HELPER, "approval helper (add it by hand in Home Assistant)"),
    ]:
        state = ha.get_state(eid)
        print(f"  {eid}: {'OK — ' + str(state.get('state')) if state else 'MISSING — ' + label}")
        ok = ok and state is not None
    return ok


def install_bridge() -> None:
    print(f"  approval-bridge automation installed ({ha.install_automation(AUTOMATION_ID, AUTOMATION)})")


def seed_calendar() -> None:
    """The DISCLOSED demo collision: soccer vs dinner at Grandma's, tomorrow.
    Names come from the LOCAL token map at runtime — never from this file."""
    from house import scrub

    tmap = scrub.load_map(config.TOKEN_MAP_PATH)
    tz = datetime.now().astimezone().tzinfo
    tomorrow = (datetime.now(tz) + timedelta(days=1)).date()
    events = [
        (scrub.rehydrate("[[P_KID1]] soccer practice", tmap), "17:00", "18:30",
         "bring cleats"),
        (scrub.rehydrate("Family dinner at [[P_GRANDMA]]'s", tmap), "17:30", "19:00",
         "SEEDED DEMO EVENT (disclosed): overlaps soccer practice"),
    ]
    for summary, start, end, desc in events:
        ha.call_service(
            "calendar",
            "create_event",
            {
                "entity_id": config.CALENDAR_ENTITY,
                "summary": summary,
                "start_date_time": f"{tomorrow}T{start}:00",
                "end_date_time": f"{tomorrow}T{end}:00",
                "description": desc,
            },
        )
        print(f"  seeded: {summary} {start}-{end}")


def main() -> None:
    print("[setup_ha] verifying prerequisites:")
    if not verify():
        sys.exit("prerequisites missing — do the two HA UI acts first")
    if "--verify" in sys.argv:
        return
    if config.SAVE_ONLY:
        sys.exit("SAVE_ONLY is on, so nothing was installed")
    print("[setup_ha] installing approval bridge:")
    install_bridge()
    if "--demo" in sys.argv:            # two made-up events for tomorrow, every time it runs
        print("[setup_ha] seeding the disclosed demo collision:")
        seed_calendar()
    print("[setup_ha] done — run `python -m house.run_all` next")


if __name__ == "__main__":
    main()
