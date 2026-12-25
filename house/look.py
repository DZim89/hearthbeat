"""One look at the real house, without changing it or telling anybody.

    python -m house.look

Reads what Hearthbeat reads from Home Assistant, runs it through the same privacy
steps, and writes the result to files in data/saved/. It turns SAVE_ONLY on by
itself. It does not open the cloud database or the cloud log. See docs/SAVE_ONLY.md."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from typing import Any

import httpx

from app.policy import load_policy
from house import ahead, config, ha, scrub, setup_ha, snapshot_mirror


def main() -> dict[str, str]:
    """Prints how each part went, with counts and no names."""
    config.SAVE_ONLY = True
    ha.requests_made.clear()
    config.SAVED_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmap = scrub.load_map(config.TOKEN_MAP_PATH)        # without it nothing can be checked, so stop here
    policy = load_policy(config.REPO_ROOT / "config" / "policy.yaml")
    outcome: dict[str, str] = {}

    def part(name: str, do) -> None:
        try:
            outcome[name] = do()
        except Exception as e:  # noqa: BLE001     (the message could quote the house)
            code = f" {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else ""
            outcome[name] = f"failed: {type(e).__name__}{code}"
        print(f"[look] {name}: {outcome[name]}")

    def snapshot() -> str:
        snap: dict[str, Any] = snapshot_mirror.build_snapshot()
        path = config.SAVED_DIR / f"snapshot-{datetime.now():%Y-%m-%d-%H%M%S}.json"
        path.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        path.chmod(0o600)
        return (f"{len(snap['entities'])} entities, {len(snap['calendar'])} calendar events, "
                f"{snap['map_hits']} names replaced")

    def evening() -> str:
        if not ahead.load_config():
            return "off, there is no ahead file"
        note = ahead.preview(policy, tmap)
        if note is None:
            return "nothing to say"
        ha.call_service("notify", config.NOTIFY_SERVICE, note)
        return f"{len(note['message'].splitlines())} lines saved"

    part("what the cloud would get", snapshot)
    part("the message about tomorrow", evening)
    part("the calendar and the approval helper", lambda: "both there" if setup_ha.verify() else "not both there")
    # Entity ids can hold a name, so the full list goes to a file.
    path = config.SAVED_DIR / f"requests-{datetime.now():%Y-%m-%d-%H%M%S}.txt"
    path.write_text("\n".join(ha.requests_made) + "\n", encoding="utf-8")
    path.chmod(0o600)
    kinds = Counter(re.sub(r"(states|calendars)/.*", r"\1/...", r) for r in ha.requests_made)
    for request, times in sorted(kinds.items()):
        print(f"[look] asked Home Assistant {times}x: {request}")
    print(f"[look] nothing was sent. The files are in {config.SAVED_DIR}")
    return outcome


if __name__ == "__main__":
    main()
