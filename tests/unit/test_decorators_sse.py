"""Decorators, Context, SSE, return-value normalization."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
from epigram import Chat, Context, chat, embed, generate
from epigram.config import Config, ModelConfig
from epigram.context import BoundModel
from epigram.conventions import di
from epigram.conventions.discovery import AI_ATTR
from epigram.errors import HTTPError
from epigram.runtime.normalize import is_stream, to_completion, to_deltas
from epigram.sse import SSEResponse, format_event
from epigram.types import Completion, Delta, Message, Usage

MODEL_CFG = ModelConfig(provider="mock", price_in_per_mtok=1.0, price_out_per_mtok=2.0)


def run(coro):
    return asyncio.run(coro)


async def drain(it):
    return [d async for d in it]


def test_decorator_attaches_metadata(caplog):
    async def post(req: Chat): ...

    out = chat(model="fast", max_tokens=64, temperature=0.3)(post)
    assert out is post
    assert getattr(post, AI_ATTR) == {
        "kind": "chat",
        "options": {"model": "fast", "prompt": None, "max_tokens": 64, "temperature": 0.3},
    }

    async def g(req): ...

    assert getattr(generate(model="m")(g), AI_ATTR)["kind"] == "generate"

    async def e(req): ...

    meta = getattr(embed(model="emb")(e), AI_ATTR)
    assert meta == {"kind": "embed", "options": {"model": "emb"}}

    async def p(req): ...

    with caplog.at_level(logging.WARNING, logger="epigram.decorators"):
        chat(model="fast", prompt="support@v3")(p)
    assert "prompt" not in caplog.text  # prompt= is resolved at startup (F408), so no warning here
    assert getattr(p, AI_ATTR)["options"]["prompt"] == "support@v3"
    assert p.__module__ == __name__


def test_format_event():
    raw = format_event("delta", {"text": "héllo"})
    assert raw == 'event: delta\ndata: {"text":"héllo"}\n\n'.encode()
    assert raw.endswith(b"\n\n")
    assert json.loads(raw.split(b"data: ")[1]) == {"text": "héllo"}


def test_sse_response_headers():
    async def body():
        yield format_event("delta", {"text": "x"})

    resp = SSEResponse(body())
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"


class FakeResolved:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def stream(self, messages, **opts):
        self.calls.append(("stream", opts))
        yield Delta(text="x")

    async def complete(self, messages, **opts):
        self.calls.append(("complete", opts))
        return Completion("x", "stop", Usage(1, 1), "m", 0.0)

    async def embed(self, texts):
        self.calls.append(("embed", {}))
        return [[1.0]]


def test_option_precedence():
    msgs = [Message(role="user", content="hi")]
    fake = FakeResolved()
    # decorator < request body < explicit call argument
    bm = BoundModel(fake, decorator={"max_tokens": 10, "temperature": 0.1}, request={"max_tokens": 20})
    run(drain(bm.stream(msgs)))
    assert fake.calls[-1][1] == {"max_tokens": 20, "temperature": 0.1}
    run(drain(bm.stream(msgs, max_tokens=30, temperature=0.9)))
    assert fake.calls[-1][1] == {"max_tokens": 30, "temperature": 0.9}
    # explicit None means "not given"
    run(bm.complete(msgs, max_tokens=None))
    assert fake.calls[-1] == ("complete", {"max_tokens": 20, "temperature": 0.1})
    # model config defaults: nothing set anywhere -> options omitted so the model applies its own defaults
    bare = BoundModel(fake)
    run(bare.complete(msgs, system="s"))
    assert fake.calls[-1] == ("complete", {"system": "s"})
    assert run(bare.embed(["a"])) == [[1.0]]


def test_context_basics_and_di_registration():
    ctx = Context(request_id="r1", key=None, tenant=None, config=Config(root=Path(".")), models={})
    assert ctx.cancelled is False
    ctx.mark_cancelled()
    assert ctx.cancelled is True
    assert ctx.model is None
    assert Context in di.CONTEXT_TYPES


def test_normalize_str_iterator():
    async def gen():
        yield "a"
        yield Delta(text="b", finish_reason="stop", usage=Usage(1, 2))

    assert is_stream(gen())
    out = run(drain(to_deltas(gen(), handler="h")))
    assert [d.text for d in out] == ["a", "b"]
    assert out[1].usage == Usage(1, 2)

    comp = run(to_completion(gen(), handler="h", model="fast", cfg=MODEL_CFG))
    assert comp.text == "ab" and comp.finish_reason == "stop" and comp.model == "fast"
    assert comp.cost_usd == pytest.approx((1 * 1.0 + 2 * 2.0) / 1e6)

    # plain str return
    assert not is_stream("hello")
    out = run(drain(to_deltas("hello", handler="h")))
    assert out == [Delta(text="hello", finish_reason="stop")]
    comp = run(to_completion("hello", handler="h", model="fast", cfg=MODEL_CFG))
    assert comp.text == "hello" and comp.usage.estimated is True


def test_normalize_completion():
    c = Completion("done", "length", Usage(3, 4), "m", 0.5)
    assert not is_stream(c)
    out = run(drain(to_deltas(c, handler="h")))
    assert out == [Delta(text="done", finish_reason="length", usage=Usage(3, 4))]
    assert run(to_completion(c, handler="h", model="x", cfg=MODEL_CFG)) is c


def test_bad_return_type_500(caplog):
    for bad in (42, None, {"a": 1}):
        with caplog.at_level(logging.ERROR, logger="epigram.runtime"), pytest.raises(HTTPError) as ei:
            run(drain(to_deltas(bad, handler="app/routes/x.py:post")))
        assert ei.value.status == 500 and ei.value.code == "internal"
        assert "app/routes/x.py:post" in caplog.text
        with pytest.raises(HTTPError):
            run(to_completion(bad, handler="h", model="m", cfg=MODEL_CFG))

    async def bad_items():
        yield 3

    with pytest.raises(HTTPError) as ei:
        run(drain(to_deltas(bad_items(), handler="h")))
    assert ei.value.status == 500
