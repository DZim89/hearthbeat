"""The privacy gateway — where local Gemma earns its keep.

deep_scrub() is the ONLY path by which free text (email bodies, calendar
titles) leaves the house:

    deterministic map PRE-pass  ->  local Gemma PII detection  ->  span redact
    ->  deterministic map POST-pass  ->  assert_clean  ->  Firestore

THE ENFORCEMENT PATH IS DIRECT LOCAL HTTP: deep_scrub calls the Gemma
(ollama) or Qwen (OpenAI-compatible) endpoint itself, deterministically —
no model ever decides whether scrubbing happens. An ADK agent/AgentTool
factory is also exported below as an OPTIONAL integration surface for
model-initiated scrubbing; it is not the enforcement path.

Gemma scans for PII the map cannot know: a teacher's name, a phone number in
a school email. The map deterministically tokenizes the KNOWN family aliases.
FAIL-CLOSED PARSING: a detector response that is prose, malformed/truncated
JSON, a non-list, or contains unusable entries raises SpanParseError — it is
never treated as "no PII found". Gemma-invalid triggers ONE Qwen fallback;
if Qwen's output is also invalid, deep_scrub raises and the caller must
retain the item for retry — nothing is written outbound. The ledger records
which tier did each pass — the demo stays honest.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
from dataclasses import dataclass
from typing import Any

from house import config, scrub

DETECT_PROMPT = """List every personal detail in the school email text below. Go through the text
line by line and look for each kind:
- name: every person or family, also a last name or first name alone, with the
  title if there is one: teachers, coaches, nurses, officers, parents, children
- school: the name of a school
- phone, email, street address, ID number

Copy each one exactly as it is written. Leave out [[TOKENS]], dates, times,
prices, room numbers, clubs, events and book titles.

Reply with ONLY a JSON array, no prose, e.g.:
[{"text": "Coach Doe", "kind": "name"}, {"text": "555-0100", "kind": "phone"}]
Reply [] if there is nothing.

TEXT:
The concert is May 3 at 6 PM. Ask Ms. Moreau or Jane Doe in Room 4.
ANSWER:
[{"text": "Ms. Moreau", "kind": "name"}, {"text": "Jane Doe", "kind": "name"}]

TEXT:
Thanks! Coach Pete
ANSWER:
[{"text": "Coach Pete", "kind": "name"}]

Now the real one.

TEXT:
"""


@dataclass
class ScrubResult:
    text: str
    map_hits: int
    model_spans: int
    tier: str


class SpanParseError(RuntimeError):
    """Detector output could not be parsed into a findings list. NEVER
    equivalent to 'no PII found' — the caller must fall back or fail."""


def _parse_spans(raw: str) -> list[str]:
    """FAIL-CLOSED parse. A 4B model may wrap JSON in prose/fences — that is
    tolerated — but an output with no JSON array, invalid/truncated JSON, a
    non-list top level, or unusable entries RAISES. A valid explicit [] is the
    only way to assert 'nothing found'."""
    if not isinstance(raw, str) or not raw.strip():
        raise SpanParseError("empty detector response")
    stripped = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:  # whole response is JSON: authoritative — a top-level object/scalar fails
        whole = json.loads(stripped)
        if not isinstance(whole, list):
            raise SpanParseError("detector JSON top level is not a list")
        arr = whole
    except json.JSONDecodeError:
        # Prose-wrapped output: only a top-level ARRAY may be extracted. If the
        # first structural character is '{', the model answered with an object —
        # never mine an inner array out of it.
        first_bracket = stripped.find("[")
        first_brace = stripped.find("{")
        if first_bracket == -1:
            raise SpanParseError("no JSON array in detector response") from None
        if first_brace != -1 and first_brace < first_bracket:
            raise SpanParseError("detector JSON top level is not a list") from None
        m = re.search(r"\[.*\]", stripped, re.DOTALL)
        if not m:
            raise SpanParseError("no JSON array in detector response") from None
        try:
            arr = json.loads(m.group(0))
        except json.JSONDecodeError as e:
            raise SpanParseError(f"invalid JSON in detector response: {e.msg}") from e
        if not isinstance(arr, list):
            raise SpanParseError("detector JSON is not a list")
    out: list[str] = []
    for i, item in enumerate(arr):
        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            out.append(item["text"])
        elif isinstance(item, str) and item.strip():
            out.append(item)
        else:
            raise SpanParseError(f"malformed detector entry at index {i}")
    return out


class NotReachable(RuntimeError):
    """The local model's machine was not found, or is not in this house. Nothing was asked."""


def _at_home(url: str, always: bool = False) -> dict[str, Any]:
    """Where to send a prompt. Raises for an address outside the house, and then nothing is sent or uploaded.
    A name is looked up once and the prompt goes to that very address, so the answer cannot change in between."""
    import httpx

    if config.MODEL_MAY_BE_OUTSIDE and not always:
        return {"url": url}
    there = httpx.URL(url)
    try:
        found = {a[4][0] for a in socket.getaddrinfo(there.host, there.port, type=socket.SOCK_STREAM)} if there.host else set()
    except (OSError, UnicodeError) as e:
        raise NotReachable("the name of the local model's machine could not be looked up") from e
    if not found or not all(config.is_at_home(address) for address in found):
        raise NotReachable("the address of the local model is not in this house (OLLAMA_BASE, QWEN_BASE)")
    if there.scheme == "https" and not config.is_at_home(there.host):
        # Its certificate is for the name, so the name would have to be looked up a second time.
        raise NotReachable("with https, the local model needs a number as its address, not a name (OLLAMA_BASE, QWEN_BASE)")
    address = min(found, key=lambda a: (":" in a, a))       # IPv4 first: many local models listen only there
    return {"url": str(there.copy_with(host=address)), "headers": {"Host": there.netloc.decode()}}


_runs_here: set[tuple[str, str]] = set()        # (server, model) that were looked up


def _not_in_the_cloud(model: str, there: dict[str, Any] | None = None) -> None:
    """Ollama passes some models on to its own cloud, also when the server is in this house. Those are not asked.
    `there` is the address that the prompt goes to. Without it only the name is looked at."""
    import httpx

    if re.search(r"[:-]cloud$", model.strip().lower()):
        raise NotReachable(f"the model {model} runs in a cloud and not in this house")
    if there is None or (config.OLLAMA_BASE, model) in _runs_here:
        return
    r = httpx.post(**{**there, "url": there["url"].removesuffix("generate") + "show"}, json={"model": model},
                   timeout=config.GATEWAY_TIMEOUT_S, trust_env=False)
    r.raise_for_status()
    if r.json().get("remote_host"):         # set for a cloud model, whatever name it was given here
        raise NotReachable(f"the model {model} runs in a cloud and not in this house")
    _runs_here.add((config.OLLAMA_BASE, model))


def ollama_generate(prompt: str, max_tokens: int = 512, picture: bytes | None = None, model: str = "",
                    timeout: float = 0) -> str:
    import httpx

    there = _at_home(f"{config.OLLAMA_BASE}/api/generate", always=picture is not None)      # a photo of the home never leaves it
    if picture is not None or not config.MODEL_MAY_BE_OUTSIDE:
        _not_in_the_cloud(model or config.GEMMA_MODEL, there)
    r = httpx.post(
        **there,
        json={
            "model": model or config.GEMMA_MODEL,
            # A picture model that thinks first would use up max_tokens before it answers.
            **({"images": [base64.b64encode(picture).decode()], "think": False} if picture else {}),
            "prompt": prompt,
            "stream": False,
            # Stay resident between the 15-min mirror cycles — a cold reload
            # under GPU contention can blow the timeout (observed live).
            "keep_alive": "5m" if model else "2h",
            "options": {
                "num_predict": max_tokens, "temperature": 0, "num_ctx": config.GEMMA_NUM_CTX,
            },
        },
        timeout=timeout or config.GATEWAY_TIMEOUT_S,
        trust_env=False,                # a proxy could be outside
    )
    r.raise_for_status()
    data = r.json()
    # Ollama drops the START of a prompt that does not fit, which is where our
    # instructions are. An answer to half a question is no answer.
    if int(data.get("prompt_eval_count") or 0) >= config.GEMMA_NUM_CTX - max_tokens:
        raise RuntimeError("prompt did not fit the local model's context window")
    if data.get("done_reason") == "length":
        raise RuntimeError("the local model's answer was cut off")
    return data.get("response", "")


def qwen_chat(prompt: str, max_tokens: int = 512) -> str:
    import httpx

    r = httpx.post(
        **_at_home(f"{config.QWEN_BASE}/chat/completions"),
        json={
            "model": config.QWEN_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
        },
        timeout=config.GATEWAY_TIMEOUT_S,
        trust_env=False,                # a proxy could be outside
    )
    r.raise_for_status()
    choice = r.json()["choices"][0]
    if choice.get("finish_reason") == "length":
        raise RuntimeError("the local model's answer was cut off")
    return choice["message"]["content"]


def _detect_via_ollama(text: str) -> list[str]:
    return _parse_spans(ollama_generate(DETECT_PROMPT + text))


def _detect_via_qwen(text: str) -> list[str]:
    return _parse_spans(qwen_chat(DETECT_PROMPT + text))


def _detect_fixture(_text: str) -> list[str]:
    path = config.REPO_ROOT / "fixtures" / "pii_findings.fixture.json"
    try:
        content = path.read_text(encoding="utf-8")
        data = json.loads(content)
    except Exception as e:
        raise SpanParseError(f"failed to read/parse fixture JSON: {e}") from e

    if not isinstance(data, dict):
        raise SpanParseError("fixture JSON root is not an object")
    if "spans" not in data:
        raise SpanParseError("fixture JSON missing 'spans' key")
    spans = data["spans"]
    if not isinstance(spans, list):
        raise SpanParseError("fixture 'spans' is not a list")

    out: list[str] = []
    for i, item in enumerate(spans):
        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            out.append(item["text"])
        else:
            raise SpanParseError(f"malformed fixture span entry at index {i}")
    return out


def detect_pii(text: str) -> tuple[list[str], str]:
    """Returns (spans, tier_used). FAIL-CLOSED: an unreachable detector or
    unparseable output triggers exactly one fallback to the other local tier;
    if that is also unusable, this RAISES — callers must not write the item."""
    if config.SIMULATED:
        return _detect_fixture(text), "fixture"
    if config.PRIVACY_TIER == "gemma":
        try:
            return _detect_via_ollama(text), "gemma"
        except Exception as e:  # noqa: BLE001 — one fallback, then fail closed
            print(f"[privacy_gateway] gemma unusable ({e}); one qwen fallback")
    return _detect_via_qwen(text), "qwen"


def deep_scrub_parts(*texts: str) -> list[ScrubResult]:
    """Scrubs the parts of one mail together: what the model finds in one part is
    taken out of all. It often misses a name that stands alone in a subject."""
    # With saving on nothing is uploaded, and house.look says what is wrong with the list.
    tmap = (scrub.load_map if config.SAVE_ONLY else scrub.load_map_for_upload)(config.TOKEN_MAP_PATH)
    mapped = [scrub.apply_map(text, tmap) for text in texts]     # deterministic PRE
    detected = [detect_pii(text) for text, _ in mapped]           # local model, in-house
    everything = list(dict.fromkeys(s for spans, _ in detected for s in spans))
    out = []
    for (text, before), (spans, tier) in zip(mapped, detected):
        text = scrub.redact_spans(text, everything, tmap.tokens())
        text, after = scrub.apply_map(text, tmap)                 # deterministic POST
        scrub.assert_clean(text, tmap)                            # hard guarantee
        out.append(ScrubResult(text, map_hits=before + after, model_spans=len(spans), tier=tier))
    return out


def deep_scrub(text: str) -> ScrubResult:
    return deep_scrub_parts(text)[0]


def make_pii_detector_agent():
    """The same detector as an ADK agent — exported for agent-as-a-tool use
    (model-initiated scrubbing) and for the architecture story. The guarantee
    path above calls the model deterministically instead."""
    from google.adk.agents import Agent
    from google.adk.models.lite_llm import LiteLlm

    base = _at_home(config.OLLAMA_BASE if config.PRIVACY_TIER == "gemma" else config.QWEN_BASE)["url"]
    if not config.MODEL_MAY_BE_OUTSIDE and any(
            value and name.lower() in ("http_proxy", "https_proxy", "all_proxy") for name, value in os.environ.items()):
        raise RuntimeError("a proxy is set, and this way of asking the local model would go through it")
    if config.PRIVACY_TIER == "gemma":
        if not config.MODEL_MAY_BE_OUTSIDE:
            _not_in_the_cloud(config.GEMMA_MODEL)
        model = LiteLlm(model=f"ollama_chat/{config.GEMMA_MODEL}", api_base=base)
    else:
        model = LiteLlm(model=f"openai/{config.QWEN_MODEL}", api_base=base, api_key="local")
    return Agent(name="pii_detector", model=model, instruction=DETECT_PROMPT)


def pii_detector_tool():
    from google.adk.tools import AgentTool

    return AgentTool(make_pii_detector_agent())
