"""Shared config for the house-side processes (the house machine / the judge container).

Secrets come from house/.env (gitignored) or, on the real house machine, fall
back to the operator's local agent vault. NOTHING here ever reaches the repo
or the cloud: HA tokens and the real token map stay on this side of the wall.
"""

from __future__ import annotations

import json
import os
from ipaddress import ip_address, ip_network
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / "house" / ".env")
load_dotenv(REPO_ROOT / ".env")

SIMULATED = os.environ.get("SIMULATED_HOME") == "1"


def is_yes(value: str | None) -> bool:
    """Anything that is not clearly a no counts, so "ture" does not start sending."""
    return (value or "").strip().lower() not in ("", "0", "false", "no", "off")


# On: read Home Assistant, but write to SAVED_DIR what would have been sent (docs/SAVE_ONLY.md).
SAVE_ONLY = is_yes(os.environ.get("SAVE_ONLY"))
SAVED_DIR = Path(os.environ.get("SAVED_DIR") or REPO_ROOT / "data" / "saved")


def _from_vault(key: str) -> str:
    """Operator-machine fallback: the local agent vault (never in the repo)."""
    path = Path(
        os.environ.get(
            "AGENT_VAULT_PATH", Path.home() / ".config" / "agent-memory" / "vault.json"
        )
    )
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get(key, ""))
    except Exception:  # noqa: BLE001
        return ""


HA_URL = os.environ.get("HA_URL") or (
    "http://ha-sim:8123" if SIMULATED else _from_vault("HASS_URL")
)
HA_TOKEN = os.environ.get("HA_TOKEN") or ("judge" if SIMULATED else _from_vault("HASS_TOKEN"))


def need_home_assistant() -> None:
    """Stops with a reason. A program that only prints its errors would try again for ever."""
    for name, value in (("HA_URL", HA_URL), ("HA_TOKEN", HA_TOKEN)):
        if not value:
            raise SystemExit(f"{name} is not set")
        if value.startswith("op://"):
            raise SystemExit(f"{name} is a 1Password reference and not the value. Start this with "
                             "`op run --env-file=<file with the references> -- <command>`, see .env.example")


TOKEN_MAP_PATH = Path(
    os.environ.get("TOKEN_MAP_PATH")
    or (
        REPO_ROOT / "fixtures" / "token_map.fixture.json"
        if SIMULATED
        else REPO_ROOT / "config" / "token_map.local.json"
    )
)

# Only the made-up family may go up with the made-up list (scrub.load_map_for_upload).
MADE_UP_FAMILY = SIMULATED

# Who is in the family and what role each has. Local only, like the token map.
MEMBERS_PATH = Path(
    os.environ.get("MEMBERS_PATH")
    or (
        REPO_ROOT / "fixtures" / "members.fixture.yaml"
        if SIMULATED
        else REPO_ROOT / "config" / "members.local.yaml"
    )
)
# Which messages the lead lets the house send without asking (house/trust.py).
TRUST_PATH = Path(os.environ.get("TRUST_PATH", REPO_ROOT / "data" / "trust.json"))
# The to-do list for house/todo.py, e.g. "todo.hearthbeat". Empty means off.
TODO_ENTITY = os.environ.get("TODO_ENTITY", "todo.hearthbeat" if SIMULATED else "")
TODO_PATH = Path(os.environ.get("TODO_PATH", REPO_ROOT / "data" / "todo.json"))
# Weather, school calendars and pantry for house/ahead.py. No file means off.
AHEAD_PATH = Path(
    os.environ.get("AHEAD_PATH")
    or (REPO_ROOT / "fixtures" / "ahead.fixture.yaml" if SIMULATED else REPO_ROOT / "config" / "ahead.local.yaml")
)
# The family's mail accounts and further calendars, for house/mailboxes.py and the mirror. No file means none.
SOURCES_PATH = Path(os.environ.get("SOURCES_PATH") or REPO_ROOT / "config" / "sources.local.yaml") if (
    os.environ.get("SOURCES_PATH") or not SIMULATED) else None
# The keys to read the mail accounts. In the home folder, because a Windows folder seen from WSL keeps no file modes.
MAIL_KEYS_DIR = Path(os.environ.get("MAIL_KEYS_DIR") or "~/.config/hearthbeat/mail").expanduser()
MAIL_STATE_PATH = Path(os.environ.get("MAIL_STATE_PATH", REPO_ROOT / "data" / "mail_seen.json"))
MAIL_SECONDS = int(os.environ.get("MAIL_SECONDS", "600"))
GOOGLE_MAIL_CLIENT_ID = os.environ.get("GOOGLE_MAIL_CLIENT_ID", "")
GOOGLE_MAIL_CLIENT_SECRET = os.environ.get("GOOGLE_MAIL_CLIENT_SECRET", "")
MICROSOFT_MAIL_CLIENT_ID = os.environ.get("MICROSOFT_MAIL_CLIENT_ID", "")
# How the family writes its wall calendar (house/wall_calendar.py), and the last reading that a person checked.
WALL_RULES_PATH = Path(os.environ.get("WALL_RULES_PATH") or (
    REPO_ROOT / "fixtures" / "wall_calendar.fixture.yaml" if SIMULATED else REPO_ROOT / "config" / "wall_calendar.local.yaml"))
WALL_DIR = Path(os.environ.get("WALL_DIR", REPO_ROOT / "data" / "wall_calendar"))
WALL_MODEL = os.environ.get("WALL_MODEL", "gemma4")     # in Ollama at home. It has to be able to look at pictures
AHEAD_STATE_PATH = Path(os.environ.get("AHEAD_STATE_PATH", REPO_ROOT / "data" / "ahead.json"))
# What was already sent, so that a lost connection does not send it twice (house/outbox.py).
OUTBOX_PATH = Path(os.environ.get("OUTBOX_PATH", REPO_ROOT / "data" / "outbox.json"))
POLLER_LOCK = REPO_ROOT / "data" / "poller.lock"
PREVIEW_DIR = Path(os.environ.get("PREVIEW_DIR", REPO_ROOT / "data" / "briefing_previews"))

# HA notify service that reaches the household lead's phone (companion app),
# e.g. "mobile_app_<device>". Set in house/.env on the real house.
NOTIFY_SERVICE = os.environ.get("NOTIFY_SERVICE", "hearth_test")
CALENDAR_ENTITY = os.environ.get("CALENDAR_ENTITY", "calendar.hearthbeat_family")
WALL_CALENDAR_ENTITY = os.environ.get("WALL_CALENDAR_ENTITY") or CALENDAR_ENTITY     # where what stands on the wall calendar is added
APPROVAL_HELPER = os.environ.get("APPROVAL_HELPER", "input_text.hearthbeat_last_approval")

WATCH_DIR = Path(os.environ.get("WATCH_DIR", REPO_ROOT / "data" / "school_inbox"))
MIRROR_SECONDS = int(os.environ.get("MIRROR_SECONDS", "900"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "20"))
JUDGE_AUTO_APPROVE_SECONDS = int(os.environ.get("JUDGE_AUTO_APPROVE_SECONDS", "30"))

# Entities worth mirroring (prefix match), beyond anything named in the map.
SNAPSHOT_PREFIXES = tuple(
    p.strip()
    for p in os.environ.get(
        "SNAPSHOT_PREFIXES",
        "media_player.,person.,calendar.,input_text.hearthbeat",
    ).split(",")
    if p.strip()
)
ENERGY_KEYWORDS = ("energy", "power_usage", "grid_power")

# Privacy tier: local Gemma via ollama, deterministic qwen fallback.
PRIVACY_TIER = os.environ.get("PRIVACY_TIER", "gemma")
OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434")
GEMMA_MODEL = os.environ.get("GEMMA_MODEL", "gemma3")
GEMMA_NUM_CTX = int(os.environ.get("GEMMA_NUM_CTX", "8192"))
QWEN_BASE = os.environ.get("QWEN_BASE", "http://127.0.0.1:8000/v1")
QWEN_MODEL = os.environ.get("QWEN_MODEL", "qwen2.5-7b")
GATEWAY_TIMEOUT_S = int(os.environ.get("GATEWAY_TIMEOUT_S", "240"))


# A yes on the web page is only the cloud's word for it. Off: the house still asks on the phone.
ACCEPT_WEB_APPROVAL = os.environ.get("ACCEPT_WEB_APPROVAL") == "1"

# Names and mail go to the local model before outside names are taken out, so it has to be in the house.
MODEL_MAY_BE_OUTSIDE = os.environ.get("MODEL_MAY_BE_OUTSIDE") == "1"
_HOME_NETWORKS = [ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16",
    "100.64.0.0/10",                    # Tailscale
    "::1/128", "fc00::/7", "fe80::/10")]


def is_at_home(address: str) -> bool:
    """An address, not a name: this machine or a home network."""
    try:
        ip = ip_address(address.partition("%")[0])
    except ValueError:
        return False
    return any(ip in network for network in _HOME_NETWORKS)


def refuse_save_only() -> None:
    """The poller tells the cloud that a message is done. With SAVE_ONLY on nobody got it, and
    the two programs that upload would send something. In a real house none of them run."""
    if SAVE_ONLY and not SIMULATED:
        raise SystemExit("SAVE_ONLY is on, so nothing would be sent. To look at the house: python -m house.look")
