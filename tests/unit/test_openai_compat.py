"""OpenAI-compatible adapter, offline via httpx.MockTransport and hand-written recordings."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from epigram.config import ModelConfig, ProviderConfig
from epigram.errors import UpstreamError
from epigram.models.openai_compat import OpenAICompatModel
from epigram.types import Message, Usage

REC = Path(__file__).resolve().parent.parent / "recordings"
MSGS = [Message(role="user", content="Say hello")]


def sse(name: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, headers={"content-type": "text/event-stream"}, content=(REC / name).read_bytes())


def make(handler, *, api_key_env: str | None = None, **model_kw):
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    cfg = ModelConfig(
        provider="openai", name="<model-id>", price_in_per_mtok=1.0, price_out_per_mtok=2.0, **model_kw
    )
    prov = ProviderConfig(api_key_env=api_key_env, base_url="https://example.test/v1")
    return OpenAICompatModel("fast", cfg, prov, http), seen


async def drain(it):
    return [d async for d in it]


def run(coro):
    return asyncio.run(coro)


def test_stream_maps_deltas_and_usage():
    m, _ = make(lambda r: sse("openai_stream_ok.sse"))
    out = run(drain(m.stream(MSGS)))
    assert "".join(d.text for d in out) == "Hello there!"
    last = out[-1]
    assert last.finish_reason == "stop"
    assert last.usage == Usage(tokens_in=12, tokens_out=3, estimated=False, tokens_cached=4)
    assert all(d.usage is None for d in out[:-1])
    comp = run(m.complete(MSGS))
    assert comp.text == "Hello there!" and comp.model == "fast"
    assert comp.cost_usd == pytest.approx((12 * 1.0 + 3 * 2.0) / 1e6)


def test_missing_usage_estimated():
    m, _ = make(lambda r: sse("openai_stream_no_usage.sse"))
    out = run(drain(m.stream(MSGS)))
    last = out[-1]
    assert last.usage is not None and last.usage.estimated is True
    assert last.usage.tokens_in >= 1 and last.usage.tokens_out >= 1
    assert last.finish_reason == "stop"


def test_finish_length():
    m, _ = make(lambda r: sse("openai_stream_length.sse"))
    out = run(drain(m.stream(MSGS)))
    assert out[-1].finish_reason == "length"
    assert out[-1].usage == Usage(9, 4)


def test_429_retryable():
    m, _ = make(lambda r: httpx.Response(429, content=(REC / "openai_error_429.json").read_bytes()))
    with pytest.raises(UpstreamError) as ei:
        run(drain(m.stream(MSGS)))
    assert ei.value.retryable is True and ei.value.before_first_token is True


def test_401_not_retryable():
    m, _ = make(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}}))
    with pytest.raises(UpstreamError) as ei:
        run(drain(m.stream(MSGS)))
    assert ei.value.retryable is False


def test_5xx_and_connect_error_retryable():
    m, _ = make(lambda r: httpx.Response(503, text="unavailable"))
    with pytest.raises(UpstreamError) as ei:
        run(drain(m.stream(MSGS)))
    assert ei.value.retryable is True

    def boom(request):
        raise httpx.ConnectError("refused", request=request)

    m, _ = make(boom)
    with pytest.raises(UpstreamError) as ei:
        run(drain(m.stream(MSGS)))
    assert ei.value.retryable is True


def test_request_body_shape():
    m, seen = make(lambda r: sse("openai_stream_ok.sse"), max_tokens=256)
    run(drain(m.stream(MSGS, system="Be brief", temperature=0.2, stop=["END"])))
    req = seen[0]
    assert str(req.url) == "https://example.test/v1/chat/completions"
    body = json.loads(req.content)
    assert body == {
        "model": "<model-id>",
        "messages": [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Say hello"}],
        "max_tokens": 256,
        "temperature": 0.2,
        "stop": ["END"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    run(drain(m.stream(MSGS, max_tokens=10)))
    body = json.loads(seen[1].content)
    assert body["max_tokens"] == 10
    assert "temperature" not in body and "stop" not in body
    run(drain(m.stream(MSGS, stop="END")))  # one string is one stop text, not one per letter
    assert json.loads(seen[2].content)["stop"] == ["END"]


def test_auth_header_from_env(monkeypatch):
    monkeypatch.setenv("EPIGRAM_TEST_KEY", "sk-test-not-real")
    m, seen = make(lambda r: sse("openai_stream_ok.sse"), api_key_env="EPIGRAM_TEST_KEY")
    run(drain(m.stream(MSGS)))
    assert seen[0].headers["authorization"] == "Bearer sk-test-not-real"

    m, seen = make(lambda r: sse("openai_stream_ok.sse"))
    run(drain(m.stream(MSGS)))
    assert "authorization" not in seen[0].headers


def test_embeddings():
    m, seen = make(lambda r: httpx.Response(200, content=(REC / "openai_embeddings_ok.json").read_bytes()))
    vecs = run(m.embed(["a", "b"]))
    assert vecs == [[0.0123, -0.0456, 0.0789], [0.5, 0.25, -0.125]]
    assert str(seen[0].url) == "https://example.test/v1/embeddings"
    assert json.loads(seen[0].content) == {"model": "<model-id>", "input": ["a", "b"]}
