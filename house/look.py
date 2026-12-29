"""One look at the real house, without changing it or telling anybody.

    python -m house.look

Reads what Hearthbeat reads from Home Assistant, runs it through the same privacy
steps, and writes the result to files in data/saved/. It turns SAVE_ONLY on by
itself. It does not open the cloud database or the cloud log. See docs/SAVE_ONLY.md."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime

import httpx

from app.policy import load_policy
from house import ahead, config, ha, scrub, snapshot_mirror


def _why(e: Exception) -> str:
    """Never the message itself, which could quote the house."""
    if not isinstance(e, httpx.HTTPError):
        return type(e).__name__
    try:
        who = "Home Assistant" if str(e.request.url).startswith(config.HA_URL) else "the local model"
    except RuntimeError:                # it does not say where it was going
        return type(e).__name__
    code = f" {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else ""
    return f"{type(e).__name__}{code} from {who}"


def main() -> dict[str, str]:
    """Prints how each part went, with counts and no names."""
    config.SAVE_ONLY = True
    ha.requests_made.clear()
    try:
        tmap = scrub.load_map(config.TOKEN_MAP_PATH)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"[look] stopped: the token map {config.TOKEN_MAP_PATH.name} could not be read ({type(e).__name__})")
    config.need_home_assistant()
    try:                                # once, because Home Assistant counts and reports wrong tokens
        there = {s.get("entity_id") for s in ha.get_states()}
    except Exception as e:  # noqa: BLE001
        sys.exit(f"[look] stopped: no answer that can be used ({_why(e)})")
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    stamp, outcome = f"{datetime.now():%Y-%m-%d-%H%M%S-%f}", {}

    def part(name: str, do) -> None:
        try:
            outcome[name] = do()
        except Exception as e:  # noqa: BLE001
            outcome[name] = f"failed: {_why(e)}"
        print(f"[look] {name}: {outcome[name]}")

    def snapshot() -> str:
        snap = snapshot_mirror.build_snapshot(needs_calendar=False)
        ha.save_to_file(f"snapshot-{stamp}.json", json.dumps(snap, ensure_ascii=False, indent=1))
        strangers, wrong_list = snapshot_mirror.unknown_people(snap, tmap), ""
        try:
            scrub.load_map_for_upload(config.TOKEN_MAP_PATH)
        except scrub.ScrubLeakError as e:
            wrong_list = f"In real use: {e}. "
        return (f"{len(snap['entities'])} entities, {len(snap['calendar'])} calendar events. "
                + (f"{snap['calendars_unread']} further calendars were not read, or only in part. "
                   if snap.get("calendars_unread") else "")
                + (f"{strangers} people are not on the token map, or only partly, so nothing would be uploaded. "
                   if strangers else "")
                + wrong_list
                + "Look in the file for names that the token map does not know")

    def evening() -> str:
        if ahead.load_config().get("tonight_at") is None:
            return "off, no ahead file with tonight_at"
        note = ahead.preview(policy, tmap)
        if note is None:
            return "nothing to say"
        ha.call_service("notify", config.NOTIFY_SERVICE, note)
        return f"{len(note['message'].splitlines())} lines saved"

    part("what the cloud would get", snapshot)
    part("the message about tomorrow", evening)
    for name, entity in (("the Hearthbeat calendar", config.CALENDAR_ENTITY), ("the approval helper", config.APPROVAL_HELPER)):
        part(name, lambda e=entity: "there" if e in there else "not there")
    # Entity ids can hold a name, so the full list goes to a file.
    ha.save_to_file(f"requests-{stamp}.txt", "\n".join(ha.requests_made))
    kinds = Counter(re.sub(r"(states|calendars)/.*", r"\1/...", r) for r in ha.requests_made)
    for request, times in sorted(kinds.items()):
        print(f"[look] asked Home Assistant {times}x: {request}")
    print(f"[look] nothing was sent. The files are in {config.SAVED_DIR}")
    return outcome


if __name__ == "__main__":
    sys.exit(any(result.startswith("failed") for result in main().values()))
