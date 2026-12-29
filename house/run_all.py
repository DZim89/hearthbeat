"""One entrypoint for all three house processes (real house AND judge mode):

    python -m house.run_all

Threads: snapshot mirror (15 min) · school-email ingest (watched folder) ·
action poller (20 s) · mail accounts (10 min, only if there is a sources file). Judge mode seeds the watched folder with two fixture
emails first, one real and one carrying a prompt injection that the mail guard
must hold, so the whole story plays out unattended."""

from __future__ import annotations

import shutil
import threading
import time

from house import config


def main() -> None:
    config.refuse_save_only()
    config.need_home_assistant()
    config.WATCH_DIR.mkdir(parents=True, exist_ok=True)
    if config.SIMULATED:
        config.OUTBOX_PATH.unlink(missing_ok=True)      # the same made-up day plays again
        # On every start, even if handled before: the emulator's database starts
        # empty each time while this folder's volume stays.
        for name in ("school_email.eml", "school_email_injected.eml"):
            src, dst = config.REPO_ROOT / "fixtures" / name, config.WATCH_DIR / name
            if src.exists() and not dst.exists():
                shutil.copy(src, dst)
                print(f"[run_all] judge mode: seeded fixture {name}")

    from house import action_poller, email_ingest, mailboxes, snapshot_mirror

    has_mail = bool(mailboxes.load().mailboxes)       # a mistake in the file stops here, with a reason
    for name, target in [
        ("mirror", snapshot_mirror.main),
        ("ingest", email_ingest.main),
        ("poller", action_poller.main),
        *([("mailboxes", mailboxes.loop)] if has_mail else []),
    ]:
        threading.Thread(target=target, name=name, daemon=True).start()
        print(f"[run_all] started {name}")

    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
