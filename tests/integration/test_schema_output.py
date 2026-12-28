"""Hosted schema output (decision R5) through real SQLite and real event logs.

The hosted providers are an httpx.MockTransport serving the hand-written recordings in tests/recordings/structured_*;
no real provider is called. Provider keys are random strings generated per test. The answers are invented text.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

import _harness
import httpx
import pytest
from _harness import PipelineHarness, chat_body, parse_sse, read_events, write_app
from starlette.testclient import TestClient

REC = Path(__file__).resolve().parent.parent / "recordings"
KEY_ENV = "EPIGRAM_T85_TEST_KEY"
OK = {"answer": "Refunds take 30 days.", "sources": ["faq"]}

TOML = """
[providers.openai]
api_key_env = "EPIGRAM_T85_TEST_KEY"
base_url = "https://openai.test/v1"
structured_output = {flag}

[providers.anthropic]
api_key_env = "EPIGRAM_T85_TEST_KEY"
base_url = "https://anthropic.test"
structured_output = {flag}

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
fallback = [{fallback}]

[models.backup]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0

[models.claude]
provider = "anthropic"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0

[policy]
request_timeout_s = {timeout}

[limits.default]
requests_per_min = 1000
tokens_per_min = 1000000
budget_usd_per_day = 100.0
budget_usd_per_month = 1000.0
"""

ROUTE = """
from pydantic import BaseModel, Field
from epigram import Chat, Context, chat, guard, stream


class Answer(BaseModel):
    answer: str = Field(description="the reply", max_length=200)
    sources: list[str]


@chat(model="{model}")
@guard.output(schema=Answer, on_fail="{on_fail}")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


class Upstream:
    """Serves recordings in order per host and keeps every request body."""

    def __init__(self, openai: list[str | int], anthropic: list[str | int] | None = None, delay_s: float = 0.0):
        self.queues = {"openai.test": list(openai), "anthropic.test": list(anthropic or [])}
        self.bodies: dict[str, list[dict[str, Any]]] = {"openai.test": [], "anthropic.test": []}
        self.delay_s = delay_s

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.bodies[host].append(json.loads(request.content))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        item = self.queues[host].pop(0)
        if isinstance(item, int):
            return httpx.Response(item, json={"error": {"type": "overloaded_error", "message": "busy"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(REC / item).read_bytes())


@pytest.fixture
def app(tmp_path, monkeypatch) -> Callable[..., tuple[PipelineHarness, Upstream]]:
    monkeypatch.setenv(KEY_ENV, "sk-test-" + secrets.token_hex(16))
    real = httpx.AsyncClient

    def make(upstream: Upstream, *, model: str = "fast", on_fail: str = "block", flag: bool = True,
             fallback: str = "", timeout: float = 30) -> tuple[PipelineHarness, Upstream]:
        monkeypatch.setattr(_harness.httpx, "AsyncClient", lambda: real(transport=httpx.MockTransport(upstream)))
        toml = TOML.format(flag=str(flag).lower(), fallback=fallback, timeout=timeout)
        route = ROUTE.replace("{model}", model).replace("{on_fail}", on_fail)
        root = write_app(tmp_path / "proj", toml, {"app/routes/chat.py": route})
        return PipelineHarness(root), upstream

    return make


def post(h: PipelineHarness, **body: Any) -> tuple[httpx.Response, dict[str, Any]]:
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/chat", json=chat_body("How long do refunds take?", **body),
                        headers={"Authorization": f"Bearer {key}"})
    recs = [x for x in read_events(h.root) if x.get("route") == "/chat"]
    return r, recs[-1]


def model_spans(rec: dict[str, Any]) -> list[dict[str, Any]]:
    return [s["attrs"] for s in rec["trace"]["spans"] if s["name"] == "epigram.model"]


def test_hosted_structured_output_recorded(app):
    # OpenAI-compatible with the flag: response_format json_schema; optional-free schema -> strict.
    h, up = app(Upstream(["structured_openai_ok.sse"]))
    r, rec = post(h, stream=False)
    assert r.status_code == 200, r.text
    assert r.json()["output"] == OK and json.loads(r.json()["text"]) == OK
    sent = up.bodies["openai.test"][0]
    rf = sent["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["name"] == "Answer" and rf["json_schema"]["strict"] is True
    schema = rf["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert "maxLength" not in schema["properties"]["answer"]  # not accepted by strict mode; pydantic checks it
    assert all(m["role"] != "system" for m in sent["messages"])  # the provider enforces the schema: no instructions
    assert rec["guard"]["output"]["schema"] == "ok"


def test_hosted_structured_output_anthropic(app):
    h, up = app(Upstream([], ["structured_anthropic_ok.sse"]), model="claude")
    r, _ = post(h, stream=False)
    assert r.status_code == 200, r.text
    assert r.json()["output"] == OK
    sent = up.bodies["anthropic.test"][0]
    fmt = sent["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    assert "system" not in sent


def test_flag_off_sends_schema_instructions(app):
    h, up = app(Upstream(["structured_openai_ok.sse"]), flag=False)
    r, _ = post(h, stream=False)
    assert r.status_code == 200, r.text
    sent = up.bodies["openai.test"][0]
    assert "response_format" not in sent
    system = sent["messages"][0]
    assert system["role"] == "system" and "JSON Schema" in system["content"] and '"sources"' in system["content"]


def test_retry_then_ok(app):
    h, up = app(Upstream(["structured_openai_invalid.sse", "structured_openai_ok.sse"]), on_fail="retry:2")
    r, rec = post(h, stream=False)
    assert r.status_code == 200, r.text
    assert r.json()["output"] == OK
    assert rec["guard"]["output"]["retries"] == 1
    retry = up.bodies["openai.test"][1]
    assert "response_format" in retry  # the retry asks for the schema too
    assert retry["messages"][-1]["role"] == "user" and "sources" in retry["messages"][-1]["content"]
    assert [s.get("reason") for s in model_spans(rec)] == [None, "schema_retry"]  # the cause in the trace


def test_fallback_model(app):
    # on_fail falls back to a model of another provider; it gets its own structured-output mode
    h, up = app(Upstream(["structured_openai_invalid.sse"], ["structured_anthropic_ok.sse"]), on_fail="fallback:claude")
    r, rec = post(h, stream=False)
    assert r.status_code == 200, r.text
    assert r.json()["output"] == OK
    assert "output_config" in up.bodies["anthropic.test"][0]
    spans = model_spans(rec)
    assert [(s["model"], s.get("reason")) for s in spans] == [("fast", None), ("claude", "schema_fallback")]


def test_chain_fallback_cause_in_trace(app):
    h, _ = app(Upstream([503, "structured_openai_ok.sse"]), fallback='"backup"')
    r, rec = post(h, stream=False)
    assert r.status_code == 200, r.text
    spans = model_spans(rec)
    assert [(s["model"], s["outcome"], s.get("reason")) for s in spans] == [
        ("fast", "error", None), ("backup", "ok", "upstream_error")]


def test_schema_failed_422(app):
    h, _ = app(Upstream(["structured_openai_invalid.sse"]))
    r, rec = post(h, stream=False)
    assert r.status_code == 422 and r.json()["error"]["code"] == "schema_failed"
    assert rec["guard"]["output"]["schema"] == "failed"


def test_schema_enforcement_failed_is_schema_failed(app):
    h, _ = app(Upstream([], ["structured_anthropic_schema_failed.sse"]), model="claude")
    r, _ = post(h, stream=False)
    assert r.status_code == 422 and r.json()["error"]["code"] == "schema_failed"


def test_done_carries_output(app):
    h, _ = app(Upstream(["structured_openai_ok.sse"]))
    r, _ = post(h, stream=True)
    evs = parse_sse(r.text)
    assert [e for e, _ in evs] == ["delta", "done"], r.text
    assert json.loads(evs[0][1]["text"]) == OK and evs[1][1]["output"] == OK


def test_length_is_failure(app):
    h, up = app(Upstream(["structured_openai_length.sse", "structured_openai_length.sse"]), on_fail="retry:1")
    r, rec = post(h, stream=False)
    assert r.status_code == 422 and r.json()["error"]["code"] == "schema_failed"
    assert len(up.bodies["openai.test"]) == 2 and rec["guard"]["output"]["retries"] == 1


def test_one_deadline_covers_retries(app):
    # Schema retries run under the request deadline; they never extend it
    h, up = app(Upstream(["structured_openai_invalid.sse"] * 4, delay_s=0.6), on_fail="retry:3", timeout=1.0)
    r, _ = post(h, stream=False)
    assert r.status_code == 504, r.text
    assert len(up.bodies["openai.test"]) == 2  # the third call never starts
