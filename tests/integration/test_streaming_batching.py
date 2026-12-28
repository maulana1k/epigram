"""Streaming hot path (decision A12). Batched SSE sends, first token at once, unchanged SSE contract, the request
is recorded after the stream. Real SQLite and event log, mock models, the app driven over raw ASGI so every send is
visible."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from _harness import BASE_TOML, CHAT_ROUTE, PipelineHarness, chat_body, parse_sse, read_events, write_app
from epigram.errors import UpstreamError
from epigram.models.base import ModelBase
from epigram.models.mock import MockModel
from epigram.runtime.auth import create_key
from epigram.sse import format_event
from epigram.types import Delta, Message, Usage


def make(tmp_path) -> PipelineHarness:
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})
    return PipelineHarness(root)


async def call(h: PipelineHarness, raw_key: str, body: dict[str, Any], on_send=None) -> list[tuple[float, dict]]:
    """One request over raw ASGI (ASGI spec 2.3, like uvicorn). Returns every message the app sent, with its time."""
    data = json.dumps(body).encode()
    sent_request = False
    done = asyncio.Event()
    out: list[tuple[float, dict]] = []

    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": data, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        out.append((time.perf_counter(), message))
        if on_send is not None:
            on_send(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            done.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/chat",
        "raw_path": b"/chat",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", f"Bearer {raw_key}".encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(data)).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    await h.app(scope, receive, send)
    return out


def bodies(messages: list[tuple[float, dict]]) -> list[bytes]:
    return [m["body"] for _, m in messages if m["type"] == "http.response.body"]


class _Gap(ModelBase):
    """First token at once, then `rest` tokens after a pause of `gap_s`."""

    def __init__(self, name, config, gap_s: float, rest: int = 3):
        self.name, self.config, self.gap_s, self.rest = name, config, gap_s, rest
        self.first_at: float | None = None
        self.second_at: float | None = None

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        self.first_at = time.perf_counter()
        yield Delta(text="first")
        await asyncio.sleep(self.gap_s)
        self.second_at = time.perf_counter()
        for _ in range(self.rest):
            yield Delta(text=" more")
        yield Delta(finish_reason="stop", usage=Usage(tokens_in=1, tokens_out=1 + self.rest))


def test_first_token_not_delayed(tmp_path):
    h = make(tmp_path)

    async def go():
        async with h.lifespan():
            raw, _ = await create_key(h.store, "acme")
            gap = _Gap("fast", h.config.models["fast"], gap_s=0.3)
            h.registry._models["fast"] = gap
            out = await call(h, raw, chat_body(stream=True))
            # also when the next tokens are ready at once: the first delta still goes out alone
            h.registry._models["fast"] = MockModel("fast", h.config.models["fast"],
                                                   script=[Delta(text=f"t{i}") for i in range(20)])
            out_ready = await call(h, raw, chat_body(stream=True))
            return gap, out, out_ready

    gap, out, out_ready = asyncio.run(go())
    chunks = bodies(out)
    assert chunks[0] == format_event("delta", {"text": "first"})
    first_sent_at = next(t for t, m in out if m["type"] == "http.response.body")
    assert gap.second_at is not None
    assert first_sent_at < gap.second_at  # sent while the model was still waiting for the next token
    assert first_sent_at - gap.first_at < 0.1
    assert bodies(out_ready)[0] == format_event("delta", {"text": "t0"})


def test_deltas_coalesced_under_load(tmp_path):
    h = make(tmp_path)
    n = 500
    script = [Delta(text=f"w{i} ") for i in range(n)]

    async def go():
        async with h.lifespan():
            raw, _ = await create_key(h.store, "acme")
            h.registry._models["fast"] = MockModel("fast", h.config.models["fast"], script=script)  # no delay
            return await call(h, raw, chat_body(stream=True))

    out = asyncio.run(go())
    chunks = bodies(out)
    assert len(chunks) < n  # fewer ASGI sends than tokens
    events = parse_sse(b"".join(chunks).decode())
    deltas = [d for e, d in events if e == "delta"]
    assert len(deltas) == n  # every delta event is still there, in order
    assert "".join(d["text"] for d in deltas) == "".join(d.text for d in script)
    assert [e for e, _ in events][-1] == "done"
    # each send carries whole events, never a split one
    assert all(c.endswith(b"\n\n") for c in chunks if c)


def test_sse_contract_unchanged(tmp_path):
    h = make(tmp_path)
    fail = UpstreamError("upstream request failed: ReadTimeout: slow", retryable=True)

    async def go():
        async with h.lifespan():
            raw, _ = await create_key(h.store, "acme")
            h.registry._models["fast"] = MockModel(
                "fast", h.config.models["fast"],
                script=[Delta(text="a"), Delta(text='b"\n'), Delta(text="é"),
                        Delta(finish_reason="stop", usage=Usage(tokens_in=4, tokens_out=3))],
            )
            ok = await call(h, raw, chat_body(stream=True))
            # "z": not the start of a provider key prefix ("x" may become "xox"), so the default output guard
            # releases it at once
            h.registry._models["fast"] = MockModel("fast", h.config.models["fast"], script=[Delta(text="z")],
                                                   fail=fail)
            err = await call(h, raw, chat_body(stream=True))
            return ok, err

    ok, err = asyncio.run(go())
    start = ok[0][1]
    assert start["type"] == "http.response.start" and start["status"] == 200
    headers = dict(start["headers"])
    request_id = headers[b"x-request-id"].decode()
    assert headers[b"content-type"] == b"text/event-stream; charset=utf-8"
    assert headers[b"cache-control"] == b"no-cache"
    assert headers[b"x-accel-buffering"] == b"no"
    assert b"content-length" not in headers
    assert ok[-1][1] == {"type": "http.response.body", "body": ok[-1][1]["body"], "more_body": False}
    done_payload = {
        "finish_reason": "stop",
        "usage": {"tokens_in": 4, "tokens_out": 3, "tokens_cached": 0, "estimated": False},
        "cost_usd": (4 * 1000.0 + 3 * 2000.0) / 1_000_000,
        "request_id": request_id,
    }
    expected = (format_event("delta", {"text": "a"}) + format_event("delta", {"text": 'b"\n'})
                + format_event("delta", {"text": "é"}) + format_event("done", done_payload))
    assert b"".join(bodies(ok)) == expected  # byte for byte

    events = parse_sse(b"".join(bodies(err)).decode())
    assert [e for e, _ in events] == ["delta", "error"]
    err_request_id = dict(err[0][1]["headers"])[b"x-request-id"].decode()
    assert events[1][1] == {"error": {"code": "timeout", "message": "the model did not respond in time",
                                      "request_id": err_request_id}}


def test_request_recorded_after_stream(tmp_path):
    h = make(tmp_path)
    written_at_end: list[int] = []

    def on_send(message):
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            written_at_end.append(h.sink.written)

    async def go():
        async with h.lifespan():
            raw, _ = await create_key(h.store, "acme")
            h.registry._models["fast"] = MockModel(
                "fast", h.config.models["fast"],
                script=[Delta(text="hi"), Delta(text=" there"),
                        Delta(finish_reason="stop", usage=Usage(tokens_in=2, tokens_out=2))],
            )
            before = h.sink.written
            out = await call(h, raw, chat_body(stream=True), on_send=on_send)
            # the app call returns only after the record is written
            return before, h.sink.written, out, h.pipeline.active_streams

    before, after, out, active = asyncio.run(go())
    assert written_at_end == [before]  # the end of the body went out before the record (accounting after D10)
    assert after == before + 1
    assert active == 0
    request_id = dict(out[0][1]["headers"])[b"x-request-id"].decode()
    records = [r for r in read_events(h.root) if r["route"] == "/chat"]
    assert len(records) == 1
    r = records[0]
    assert r["request_id"] == request_id and r["status"] == 200 and r["error_code"] is None
    assert (r["tokens_in"], r["tokens_out"], r["finish_reason"], r["cancelled"]) == (2, 2, "stop", False)


class _Burst(ModelBase):
    """Bursts of `size` tokens that are ready at once, with a short wait between bursts."""

    def __init__(self, name, config, bursts: int, size: int):
        self.name, self.config, self.bursts, self.size = name, config, bursts, size

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        for b in range(self.bursts):
            await asyncio.sleep(0.002)
            for i in range(self.size):
                yield Delta(text=f"{b}.{i} ")
        yield Delta(finish_reason="stop", usage=Usage(tokens_in=1, tokens_out=self.bursts * self.size))


def test_slow_client_keeps_every_delta_in_order(tmp_path):
    """A send that has to wait (slow client) while the model is waiting too: nothing is lost or reordered."""
    h = make(tmp_path)

    async def go():
        async with h.lifespan():
            raw, _ = await create_key(h.store, "acme")
            h.registry._models["fast"] = _Burst("fast", h.config.models["fast"], bursts=20, size=5)
            data = json.dumps(chat_body(stream=True)).encode()
            sent_request = False
            done = asyncio.Event()
            chunks: list[bytes] = []

            async def receive():
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {"type": "http.request", "body": data, "more_body": False}
                await done.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.body":
                    await asyncio.sleep(0.003)  # the transport is paused: the send waits
                    chunks.append(message["body"])
                    if not message.get("more_body", False):
                        done.set()

            scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
                     "method": "POST", "scheme": "http", "path": "/chat", "raw_path": b"/chat", "query_string": b"",
                     "root_path": "", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8000),
                     "headers": [(b"authorization", f"Bearer {raw}".encode()), (b"content-type", b"application/json"),
                                 (b"content-length", str(len(data)).encode())]}
            await h.app(scope, receive, send)
            return chunks, h.pipeline.active_streams

    chunks, active = asyncio.run(go())
    events = parse_sse(b"".join(chunks).decode())
    expected = "".join(f"{b}.{i} " for b in range(20) for i in range(5))
    assert "".join(d["text"] for e, d in events if e == "delta") == expected
    assert [e for e, _ in events].count("delta") == 100 and events[-1][0] == "done"
    assert events[-1][1]["usage"]["tokens_out"] == 100
    assert active == 0
