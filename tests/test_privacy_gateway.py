"""P0: the house privacy parser must FAIL CLOSED — unparseable detector
output is never 'no PII found', and both-tiers-invalid means no write."""

import json

import pytest

from house import email_ingest, privacy_gateway as pg


# ---- _parse_spans ----------------------------------------------------------

def test_valid_empty_array_is_valid_nothing_found():
    assert pg._parse_spans("[]") == []


def test_valid_findings_parse():
    raw = 'Here you go: [{"text": "Jane Doe", "kind": "name"}, "555-0100"]'
    assert pg._parse_spans(raw) == ["Jane Doe", "555-0100"]


@pytest.mark.parametrize("raw,label", [
    ("I could not find any personal information in this text.", "prose"),
    ('[{"text": "Jane', "truncated JSON"),
    ('{"spans": []}', "object not list"),
    ('[{"kind": "name"}]', "entry without text"),
    ('[42]', "non-string entry"),
    ('[""]', "blank entry"),
    ("", "empty"),
])
def test_invalid_output_raises(raw, label):
    with pytest.raises(pg.SpanParseError):
        pg._parse_spans(raw)


# ---- detect_pii fallback chain ---------------------------------------------

def test_gemma_invalid_falls_back_to_valid_qwen(monkeypatch):
    monkeypatch.setattr(pg.config, "SIMULATED", False)
    monkeypatch.setattr(pg.config, "PRIVACY_TIER", "gemma")
    monkeypatch.setattr(pg, "_detect_via_ollama",
                        lambda t: (_ for _ in ()).throw(pg.SpanParseError("prose")))
    monkeypatch.setattr(pg, "_detect_via_qwen", lambda t: ["Jane Doe"])
    spans, tier = pg.detect_pii("some text")
    assert spans == ["Jane Doe"] and tier == "qwen"


def test_both_tiers_invalid_raises(monkeypatch):
    monkeypatch.setattr(pg.config, "SIMULATED", False)
    monkeypatch.setattr(pg.config, "PRIVACY_TIER", "gemma")
    monkeypatch.setattr(pg, "_detect_via_ollama",
                        lambda t: (_ for _ in ()).throw(pg.SpanParseError("prose")))
    monkeypatch.setattr(pg, "_detect_via_qwen",
                        lambda t: (_ for _ in ()).throw(pg.SpanParseError("also prose")))
    with pytest.raises(pg.SpanParseError):
        pg.detect_pii("some text")


# ---- both-invalid means NO ingest write ------------------------------------

class _RecorderDB:
    def __init__(self):
        self.writes = 0

    def collection(self, *_):
        return self

    def document(self, *_):
        return self

    def set(self, *_ , **__):
        self.writes += 1


def test_both_invalid_blocks_ingest_write(monkeypatch, tmp_path):
    eml = tmp_path / "mail.eml"
    eml.write_bytes(b"From: a@b.c\nSubject: hi\n\nbody text\n")
    recorder = _RecorderDB()
    monkeypatch.setattr(email_ingest, "db", lambda: recorder)
    monkeypatch.setattr(email_ingest.config, "TOKEN_MAP_PATH",
                        email_ingest.config.REPO_ROOT / "fixtures" / "token_map.fixture.json")
    monkeypatch.setattr(email_ingest.mail_guard, "model_verdict", lambda t: ("clean", "gemma"))
    monkeypatch.setattr(
        email_ingest, "deep_scrub_parts",
        lambda *t: (_ for _ in ()).throw(pg.SpanParseError("both tiers invalid")),
    )
    with pytest.raises(pg.SpanParseError):
        email_ingest.ingest_file(eml)
    assert recorder.writes == 0          # nothing reached Firestore
    assert eml.exists()                  # file retained for retry — not moved


@pytest.mark.parametrize("seen_in", ["Party", "retires"])
def test_a_name_found_in_one_part_leaves_both(monkeypatch, tmp_path, seen_in):
    eml = tmp_path / "mail.eml"
    eml.write_bytes(b"From: a@b.c\nSubject: Party for Mr. Kowal\n\nMr. Kowal retires Friday.\n")
    sent = []
    recorder = _RecorderDB()
    monkeypatch.setattr(recorder, "set", sent.append, raising=False)
    monkeypatch.setattr(email_ingest, "db", lambda: recorder)
    monkeypatch.setattr(email_ingest.config, "TOKEN_MAP_PATH",
                        email_ingest.config.REPO_ROOT / "fixtures" / "token_map.fixture.json")
    monkeypatch.setattr(email_ingest.mail_guard, "model_verdict", lambda t: ("clean", "qwen"))
    monkeypatch.setattr(pg, "detect_pii",
                        lambda t: (["Mr. Kowal"] if seen_in in t else [], "qwen"))
    email_ingest.ingest_file(eml)
    assert sent[0]["subject"] == "Party for [[REDACTED_0]]"
    assert sent[0]["body"] == "[[REDACTED_0]] retires Friday."


# ---- _detect_fixture fail-closed -------------------------------------------

def test_detect_fixture_valid_returns_spans():
    spans = pg._detect_fixture("dummy text")
    assert len(spans) > 0
    assert "Mrs. Alvarez" in spans


def test_detect_fixture_explicit_empty_list(monkeypatch, tmp_path):
    fake_fixtures = tmp_path / "fixtures"
    fake_fixtures.mkdir()
    (fake_fixtures / "pii_findings.fixture.json").write_text('{"spans": []}', encoding="utf-8")
    monkeypatch.setattr(pg.config, "REPO_ROOT", tmp_path)
    assert pg._detect_fixture("dummy text") == []


@pytest.mark.parametrize("payload,label", [
    ("not json at all", "corrupt json"),
    ("[]", "root is list"),
    ('{"no_spans_key": []}', "missing spans"),
    ('{"spans": "not a list"}', "non-list spans"),
    ('{"spans": [{"kind": "name"}]}', "missing text"),
    ('{"spans": [{"text": ""}]}', "empty text"),
    ('{"spans": [{"text": 123}]}', "non-string text"),
    ('{"spans": ["just string"]}', "non-dict span"),
])
def test_detect_fixture_invalid_raises_span_parse_error(monkeypatch, tmp_path, payload, label):
    fake_fixtures = tmp_path / "fixtures"
    fake_fixtures.mkdir(exist_ok=True)
    (fake_fixtures / "pii_findings.fixture.json").write_text(payload, encoding="utf-8")
    monkeypatch.setattr(pg.config, "REPO_ROOT", tmp_path)
    with pytest.raises(pg.SpanParseError):
        pg._detect_fixture("dummy text")


def test_a_cut_off_qwen_answer_is_no_answer(monkeypatch):
    import httpx

    reply = {"choices": [{"finish_reason": "length", "message": {"content": "[]"}}]}
    monkeypatch.setattr(
        httpx, "post",
        lambda *a, **k: type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: reply})(),
    )
    with pytest.raises(RuntimeError, match="cut off"):
        pg.qwen_chat("text")
    reply["choices"][0]["finish_reason"] = "stop"
    assert pg.qwen_chat("text") == "[]"
