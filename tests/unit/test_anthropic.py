"""Anthropic adapter, offline via httpx.MockTransport and hand-written recordings."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from epigram.config import ModelConfig, ProviderConfig
from epigram.errors import UpstreamError
from epigram.models.anthropic import AnthropicModel
from epigram.types import Message, Usage

REC = Path(__file__).resolve().parent.parent / "recordings"
MSGS = [
    Message(role="system", content="You are terse."),
    Message(role="user", content="Hi"),
    Message(role="assistant", content="Hello"),
    Message(role="user", content="Again"),
]


def sse(name: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(REC / name).read_bytes())


def make(handler, *, api_key_env: str | None = None, base_url: str | None = None):
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    cfg = ModelConfig(
        provider="anthropic", name="<model-id>", price_in_per_mtok=3.0, price_out_per_mtok=15.0, max_tokens=300
    )
    prov = ProviderConfig(api_key_env=api_key_env, base_url=base_url)
    return AnthropicModel("smart", cfg, prov, http), seen


async def drain(it):
    return [d async for d in it]


def run(coro):
    return asyncio.run(coro)


def test_stream_maps_events():
    m, _ = make(lambda r: sse("anthropic_stream_ok.sse"))
    out = run(drain(m.stream(MSGS)))
    assert "".join(d.text for d in out) == "Hello there"
    assert out[-1].finish_reason == "stop"
    assert out[-1].usage == Usage(tokens_in=25, tokens_out=15)
    assert all(d.usage is None for d in out[:-1])


def test_system_messages_moved_to_system_field():
    m, seen = make(lambda r: sse("anthropic_stream_ok.sse"))
    run(drain(m.stream(MSGS, system="Extra", temperature=0.5, stop=["X"])))
    body = json.loads(seen[0].content)
    assert str(seen[0].url) == "https://api.anthropic.com/v1/messages"
    assert body["system"] == "Extra\nYou are terse."
    assert [x["role"] for x in body["messages"]] == ["user", "assistant", "user"]
    assert body["model"] == "<model-id>"
    assert body["max_tokens"] == 300
    assert body["temperature"] == 0.5
    assert body["stop_sequences"] == ["X"]
    assert body["stream"] is True

    run(drain(m.stream([Message(role="user", content="x")])))
    body = json.loads(seen[1].content)
    assert "system" not in body and "temperature" not in body and "stop_sequences" not in body


def test_max_tokens_finish_length():
    m, _ = make(lambda r: sse("anthropic_stream_max_tokens.sse"))
    out = run(drain(m.stream(MSGS)))
    assert out[-1].finish_reason == "length"
    assert out[-1].usage == Usage(10, 2)


def test_overloaded_retryable():
    m, _ = make(lambda r: sse("anthropic_overloaded.sse"))
    with pytest.raises(UpstreamError) as ei:
        run(drain(m.stream(MSGS)))
    assert ei.value.retryable is True
    assert ei.value.before_first_token is True

    m, _ = make(lambda r: httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}}))
    with pytest.raises(UpstreamError) as ei:
        run(drain(m.stream(MSGS)))
    assert ei.value.retryable is True

    m, _ = make(lambda r: httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error"}}))
    with pytest.raises(UpstreamError) as ei:
        run(drain(m.stream(MSGS)))
    assert ei.value.retryable is False


def test_headers(monkeypatch):
    monkeypatch.setenv("EPIGRAM_TEST_ANTHROPIC", "test-key-not-real")
    m, seen = make(lambda r: sse("anthropic_stream_ok.sse"), api_key_env="EPIGRAM_TEST_ANTHROPIC")
    run(drain(m.stream(MSGS)))
    h = seen[0].headers
    assert h["x-api-key"] == "test-key-not-real"
    assert h["anthropic-version"] == "2023-06-01"
    assert h["content-type"] == "application/json"
    with pytest.raises(NotImplementedError, match="anthropic has no embeddings API"):
        run(m.embed(["x"]))
