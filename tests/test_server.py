"""Mission Control run-window belt filter — FAIL-CLOSED semantics: the exact
run_id equality filter lives in the Firestore queries (app/server.py
missioncontrol()); this belt additionally requires every displayed row to sit
inside the run's own server-timestamp window, with only a disclosed ±10s
clock-skew tolerance. Missing timestamps show nothing."""

from datetime import datetime, timedelta, timezone
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from app.server import _within_run_window

T0 = datetime(2026, 8, 31, 13, 45, tzinfo=timezone.utc)
T_END = T0 + timedelta(minutes=3)
ROOT = Path(__file__).resolve().parents[1]
# Empty home so ambient ADC under the developer workstation HOME cannot leak in.
_CLEAN_HOME = tempfile.mkdtemp(prefix="hearthbeat-test-home-")


def _doc(offset_s):
    return {"created_at": T0 + timedelta(seconds=offset_s)}


def _clean_subprocess_env(**extra: str) -> dict[str, str]:
    """Minimal env for isolated FastAPI checks — no ambient Google/token bleed."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": _CLEAN_HOME,
        "USERPROFILE": _CLEAN_HOME,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    # Preserve Windows process-bootstrap vars when present (CI is Linux).
    for key in ("SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "COMSPEC"):
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(extra)
    return env


def _run_isolated(script: str, env: dict[str, str]) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_row_inside_window_shown():
    assert _within_run_window(_doc(30), T0, T_END)


def test_row_before_window_hidden():
    assert not _within_run_window(_doc(-11), T0, T_END)


def test_row_after_window_hidden():
    assert not _within_run_window(_doc(180 + 11), T0, T_END)


def test_exact_boundaries_with_disclosed_skew():
    assert _within_run_window(_doc(-10), T0, T_END)       # start - 10s: allowed
    assert _within_run_window(_doc(180 + 10), T0, T_END)  # end + 10s: allowed
    assert not _within_run_window(_doc(-10.5), T0, T_END)
    assert not _within_run_window(_doc(190.5), T0, T_END)


def test_running_run_uses_now_as_end():
    now = datetime.now(timezone.utc)
    assert _within_run_window({"created_at": now - timedelta(seconds=10)},
                              now - timedelta(minutes=5), None)
    assert not _within_run_window({"created_at": now - timedelta(minutes=10)},
                                  now - timedelta(minutes=5), None)


def test_missing_timestamps_fail_closed():
    assert not _within_run_window({}, T0, T_END)          # row without created_at
    assert not _within_run_window(_doc(0), None, None)    # run without started_at
    assert not _within_run_window({}, None, None)


# ---- provenance badge -------------------------------------------------------

def test_pure_scheduled_run_renders_green():
    from app.server import _provenance_badge
    label, cls, by = _provenance_badge(
        {"trigger_source": "scheduled", "triggered_by": "sa@x",
         "current_trigger_source": "scheduled", "current_triggered_by": "sa@x"})
    assert (label, cls, by) == ("scheduled", "scheduled", "sa@x")


def test_manual_resume_renders_mixed_never_scheduled_only():
    from app.server import _provenance_badge
    label, cls, by = _provenance_badge(
        {"trigger_source": "scheduled", "triggered_by": "sa@x", "attempt": 2,
         "current_trigger_source": "manual", "current_triggered_by": "operator"})
    assert "scheduled initial" in label and "manual resume" in label and "2" in label
    assert cls == "manual"           # the green class is unreachable when mixed
    assert by == "sa@x → operator"


def test_manual_only_run_renders_manual():
    from app.server import _provenance_badge
    label, cls, _ = _provenance_badge(
        {"trigger_source": "manual", "triggered_by": "op"})
    assert (label, cls) == ("manual", "manual")


def test_scheduled_manual_scheduled_renders_mixed_chain():
    from app.server import _provenance_badge
    doc = {
        "trigger_source": "scheduled", "triggered_by": "sa@x", "attempt": 3,
        "current_trigger_source": "scheduled", "current_triggered_by": "sa@x",
        "attempt_history": [
            {"attempt": 1, "source": "scheduled", "principal": "sa@x"},
            {"attempt": 2, "source": "manual", "principal": "operator"},
            {"attempt": 3, "source": "scheduled", "principal": "sa@x"},
        ]
    }
    label, cls, by = _provenance_badge(doc)
    assert label == "scheduled → manual → scheduled (attempt 3)"
    assert cls == "manual"  # mixed provenance MUST NOT be green scheduled
    assert by == "sa@x → operator → sa@x"


def test_pure_scheduled_with_history_renders_green():
    from app.server import _provenance_badge
    doc = {
        "trigger_source": "scheduled", "triggered_by": "sa@x", "attempt": 2,
        "current_trigger_source": "scheduled", "current_triggered_by": "sa@x",
        "attempt_history": [
            {"attempt": 1, "source": "scheduled", "principal": "sa@x"},
            {"attempt": 2, "source": "scheduled", "principal": "sa@x"},
        ]
    }
    label, cls, by = _provenance_badge(doc)
    assert label == "scheduled"
    assert cls == "scheduled"
    assert by == "sa@x"


def test_health_is_public_liveness():
    """Cloud Scheduler / compose kickoff probe the process here. Keep it
    public, secret-free, and 200 as long as the worker is up — even when
    Google/Firestore credential env vars are absent.

    Import runs in a fresh subprocess with a minimal env so ambient host
    credentials cannot leak into the check.
    """
    script = (
        "from fastapi.testclient import TestClient\n"
        "from app.server import api\n"
        "with TestClient(api) as client:\n"
        "    r = client.get('/health')\n"
        "assert r.status_code == 200\n"
        "body = r.json()\n"
        "assert body['ok'] == 'true'\n"
        "assert body['service'] == 'hearthbeat'\n"
    )
    _run_isolated(script, _clean_subprocess_env())


def test_trigger_rejects_missing_token_without_credentials():
    """Manual /trigger stays closed when HEARTH_TRIGGER_TOKEN is unset."""
    script = (
        "from fastapi.testclient import TestClient\n"
        "from app.server import api\n"
        "with TestClient(api) as client:\n"
        "    r = client.post('/trigger')\n"
        "assert r.status_code == 403\n"
    )
    _run_isolated(script, _clean_subprocess_env())


def test_trigger_rejects_mismatched_token_without_credentials():
    """Wrong X-Hearth-Token also stays closed outside simulated mode."""
    script = (
        "from fastapi.testclient import TestClient\n"
        "from app.server import api\n"
        "with TestClient(api) as client:\n"
        "    r = client.post('/trigger', headers={'X-Hearth-Token': 'wrong-token'})\n"
        "assert r.status_code == 403\n"
    )
    _run_isolated(script, _clean_subprocess_env(HEARTH_TRIGGER_TOKEN="expected-token"))


def test_trigger_valid_token_passes_auth_without_credentials():
    """Correct X-Hearth-Token clears auth; missing egress guard then 500s
    before any run is claimed (no Firestore touch required for this assert)."""
    script = (
        "from fastapi.testclient import TestClient\n"
        "from app.server import api\n"
        "with TestClient(api) as client:\n"
        "    r = client.post('/trigger', headers={'X-Hearth-Token': 'expected-token'})\n"
        "assert r.status_code == 500, r.text\n"
        "assert 'egress' in r.json()['detail'].lower()\n"
    )
    _run_isolated(script, _clean_subprocess_env(HEARTH_TRIGGER_TOKEN="expected-token"))


def test_trigger_simulated_home_skips_token_without_credentials():
    """SIMULATED_HOME=1 opens manual trigger auth; without the emulator host
    the request clears the token gate then hits the judge-mode db() guard."""
    script = (
        "from fastapi.testclient import TestClient\n"
        "from app.server import api\n"
        "with TestClient(api) as client:\n"
        "    try:\n"
        "        client.post('/trigger')\n"
        "        raise AssertionError('expected FIRESTORE_EMULATOR_HOST RuntimeError')\n"
        "    except RuntimeError as exc:\n"
        "        assert 'FIRESTORE_EMULATOR_HOST' in str(exc), exc\n"
    )
    _run_isolated(script, _clean_subprocess_env(SIMULATED_HOME="1"))
