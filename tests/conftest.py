import pytest

from house import config


@pytest.fixture(autouse=True)
def own_outbox(monkeypatch, tmp_path_factory):
    """No test reads or writes this machine's own record of what was sent."""
    monkeypatch.setattr(config, "OUTBOX_PATH", tmp_path_factory.mktemp("outbox") / "outbox.json")
    monkeypatch.setattr(config, "MADE_UP_FAMILY", True)
