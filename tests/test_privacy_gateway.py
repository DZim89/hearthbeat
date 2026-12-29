"""P0: the house privacy parser must FAIL CLOSED — unparseable detector
output is never 'no PII found', and both-tiers-invalid means no write."""

import json

import httpx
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


@pytest.mark.parametrize("host, ok", [
    ("127.0.0.1", True), ("localhost", True), ("192.168.1.20", True), ("10.1.2.3", True), ("100.100.1.1", True),
    ("[::1]", True), ("[fd00::1]", True), ("box.lan", True), ("ollama", True),
    ("8.8.8.8", False), ("172.32.0.1", False), ("ai.example.com", False), ("two.lan", False), ("public.lan", False),
    ("134744072", False), ("0x8080808", False), ("[2001:4860::1]", False), ("[::ffff:8.8.8.8]", False), ("nobody.lan", False)])
def test_the_local_model_has_to_be_in_the_house(names, monkeypatch, host, ok):
    try:
        assert pg._at_home(f"http://{host}:8000/v1")["url"] and ok
    except RuntimeError:
        assert not ok


NAMES = {"box.lan": ["192.168.1.20"], "ollama": ["172.18.0.3", "fd00::3"], "localhost": ["::1", "127.0.0.1"],
         "ai.example.com": ["8.8.8.8"], "public.lan": ["8.8.8.8"], "two.lan": ["192.168.1.20", "8.8.8.8"]}


@pytest.fixture
def names(monkeypatch):
    """Names are looked up here. Addresses, also strange ones, are read as the system does."""
    real, asked = pg.socket.getaddrinfo, []

    def look_up(host, port, **kwargs):
        asked.append(host)
        if host in NAMES:
            return [(0, 0, 0, "", (address, port)) for address in NAMES[host]]
        return real(host, port, flags=pg.socket.AI_NUMERICHOST, **kwargs)

    monkeypatch.setattr(pg.socket, "getaddrinfo", look_up)
    return asked


def test_the_prompt_goes_to_the_address_that_was_checked(names, monkeypatch):
    """A name that is looked up twice could answer with another address the second time."""
    from house import config
    sent = []
    monkeypatch.setattr(httpx, "post", lambda url, **k: sent.append((url, k["headers"])) or httpx.Response(
        200, request=httpx.Request("POST", url), json={"choices": [{"message": {"content": "[]"}}], "response": "[]"}))
    monkeypatch.setattr(config, "QWEN_BASE", "http://box.lan:8000/v1")
    monkeypatch.setattr(config, "OLLAMA_BASE", "http://ollama:11434")
    pg.qwen_chat("x")
    pg.ollama_generate("x")
    assert sent == [("http://192.168.1.20:8000/v1/chat/completions", {"Host": "box.lan:8000"}),
                    ("http://172.18.0.3:11434/api/show", {"Host": "ollama:11434"}),
                    ("http://172.18.0.3:11434/api/generate", {"Host": "ollama:11434"})]
    assert names == ["box.lan", "ollama"]


def test_with_https_a_name_is_refused_because_it_would_be_looked_up_twice(names, monkeypatch):
    from house import config
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("sent"))
    for name in ("QWEN_BASE", "OLLAMA_BASE"):
        monkeypatch.setattr(config, name, "https://box.lan/v1")
    for ask in (pg.qwen_chat, pg.ollama_generate, lambda text: pg.make_pii_detector_agent()):
        with pytest.raises(RuntimeError, match="with https"):
            ask("Riley")
    assert pg._at_home("https://192.168.1.20/v1")["url"] == "https://192.168.1.20/v1"


@pytest.mark.parametrize("base", ["https://ai.example.com/v1", "http://box.lan@ai.example.com", "http://box.lan:1@8.8.8.8"])
def test_nothing_is_sent_to_a_model_outside(names, monkeypatch, base):
    from house import config
    sent = []
    monkeypatch.setattr(httpx, "post", lambda url, **k: sent.append(k["trust_env"]) or httpx.Response(
        200, request=httpx.Request("POST", url), json={"choices": [{"message": {"content": "[]"}}], "response": "[]"}))
    for name in ("QWEN_BASE", "OLLAMA_BASE"):
        monkeypatch.setattr(config, name, base)
    for ask in (pg.qwen_chat, pg.ollama_generate, lambda text: pg.make_pii_detector_agent()):
        with pytest.raises(RuntimeError, match="not in this house"):
            ask("Riley")
    assert sent == []
    monkeypatch.setattr(config, "MODEL_MAY_BE_OUTSIDE", True)
    assert pg.qwen_chat("x") == "[]" and sent == [False]


def test_the_agent_does_not_ask_through_a_proxy(monkeypatch):
    from house import config
    monkeypatch.setattr(config, "QWEN_BASE", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:1")
    with pytest.raises(RuntimeError, match="proxy"):
        pg.make_pii_detector_agent()
