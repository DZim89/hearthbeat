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
AHEAD_STATE_PATH = Path(os.environ.get("AHEAD_STATE_PATH", REPO_ROOT / "data" / "ahead.json"))
# What was already sent, so that a lost connection does not send it twice (house/outbox.py).
OUTBOX_PATH = Path(os.environ.get("OUTBOX_PATH", REPO_ROOT / "data" / "outbox.json"))
POLLER_LOCK = REPO_ROOT / "data" / "poller.lock"
PREVIEW_DIR = Path(os.environ.get("PREVIEW_DIR", REPO_ROOT / "data" / "briefing_previews"))

# HA notify service that reaches the household lead's phone (companion app),
# e.g. "mobile_app_<device>". Set in house/.env on the real house.
NOTIFY_SERVICE = os.environ.get("NOTIFY_SERVICE", "hearth_test")
CALENDAR_ENTITY = os.environ.get("CALENDAR_ENTITY", "calendar.hearthbeat_family")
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


def is_at_home(host: str) -> bool:
    """By the name or address alone: this machine, a home network, or a name that only exists in one."""
    host = host.strip("[]").rstrip(".").lower()
    try:
        address = ip_address(host.partition("%")[0])
        return any(address in network for network in _HOME_NETWORKS)
    except ValueError:
        pass
    if "." in host:
        return host.endswith((".lan", ".local", ".home", ".home.arpa", ".internal", ".localhost"))
    # One word is a machine at home or a container. "134744072" and "0x8080808" are addresses in disguise.
    return bool(host) and not host.isdigit() and not host.startswith("0x")


def refuse_save_only() -> None:
    """The poller tells the cloud that a message is done. With SAVE_ONLY on nobody got it, and
    the two programs that upload would send something. In a real house none of them run."""
    if SAVE_ONLY and not SIMULATED:
        raise SystemExit("SAVE_ONLY is on, so nothing would be sent. To look at the house: python -m house.look")
