"""Request pipeline (real SQLite + evlog in tmp_path, mock models)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, PipelineHarness, chat_body, parse_sse, read_events, write_app
from epigram.errors import UpstreamError
from epigram.models.base import ModelBase
from epigram.models.mock import MockModel
from epigram.runtime.auth import create_key
from epigram.types import Delta, Message
from starlette.testclient import TestClient

PLAIN_ROUTE = """
from epigram import Context


async def get(ctx: Context):
    return {"tenant": ctx.tenant.name, "key_prefix": ctx.key.prefix}
"""

LIMITS = """
[limits.tight]
requests_per_min = 2

[limits.tokens]
tokens_per_min = 100

[limits.poor]
budget_usd_per_day = 0.005
"""


def make(tmp_path, extra_toml: str = "", files: dict[str, str] | None = None) -> PipelineHarness:
    routes = {"app/routes/chat.py": CHAT_ROUTE, "app/routes/plain.py": PLAIN_ROUTE, **(files or {})}
    root = write_app(tmp_path / "proj", BASE_TOML + LIMITS + extra_toml, routes)
    return PipelineHarness(root)


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_chat_streams_sse_events_in_order(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/chat", json=chat_body(), headers=auth(key))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    events = parse_sse(r.text)
    assert [e for e, _ in events] == ["delta", "delta", "delta", "done"]
    assert "".join(d["text"] for e, d in events if e == "delta") == "Hello from mock"
    done = events[-1][1]
    assert set(done) == {"finish_reason", "usage", "cost_usd", "request_id"}
    assert done["finish_reason"] == "stop"
    assert done["request_id"] == r.headers["x-request-id"]
    assert done["usage"]["tokens_out"] == 3 and done["usage"]["estimated"] is False
    assert set(done["usage"]) == {"tokens_in", "tokens_out", "tokens_cached", "estimated"}
    expected = (done["usage"]["tokens_in"] * 1000.0 + 3 * 2000.0) / 1_000_000
    assert done["cost_usd"] == pytest.approx(expected)


def test_chat_json_mode(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/chat", json=chat_body(stream=False), headers=auth(key))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert body["text"] == "Hello from mock"
    assert body["finish_reason"] == "stop"
    assert body["model"] == "fast"
    assert body["request_id"] == r.headers["x-request-id"]
    assert body["usage"]["tokens_out"] == 3
    assert body["cost_usd"] > 0


def test_missing_key_401_json(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        r = client.post("/chat", json=chat_body())
        r2 = client.post("/chat", json=chat_body(), headers={"Authorization": "Bearer ep_nope"})
    for resp in (r, r2):
        assert resp.status_code == 401
        err = resp.json()["error"]
        assert err["code"] == "unauthorized"
        assert err["request_id"] == resp.headers["x-request-id"]
        assert resp.headers["www-authenticate"] == "Bearer"


def test_rate_limited_429_retry_after(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client, limits="tight")
        assert client.post("/chat", json=chat_body(), headers=auth(key)).status_code == 200
        assert client.post("/chat", json=chat_body(), headers=auth(key)).status_code == 200
        r = client.post("/chat", json=chat_body(), headers=auth(key))
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "rate_limited"
        assert 1 <= int(r.headers["retry-after"]) <= 60

        # A cost the bucket can never hold: RateLimiter reports INT64_MAX, clamped to 3600 s.
        tkey = h.key(client, limits="tokens")
        r = client.post("/chat", json=chat_body(max_tokens=5000), headers=auth(tkey))
        assert r.status_code == 429
        assert r.headers["retry-after"] == "3600"


def test_token_bucket_corrected_after_usage(tmp_path):
    # tokens_per_min = 100; each request estimates input + 60 but really uses only a handful of tokens.
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client, limits="tokens")
        for _ in range(4):
            r = client.post("/chat", json=chat_body(max_tokens=60), headers=auth(key))
            assert r.status_code == 200, r.text
        # Without correction the second request would already have been refused (100 - 62 < 62).
        r = client.post("/chat", json=chat_body(max_tokens=99), headers=auth(key))
        assert r.status_code == 429


def test_budget_exceeded_402(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client, limits="poor")  # $0.005 a day; one request costs about $0.007
        # the default max_tokens (1024 at $2000/M) cannot be reserved; a 1-token cap reserves about $0.004 (decision R5)
        r = client.post("/chat", json=chat_body(), headers=auth(key))
        assert r.status_code == 402 and "reserves up to" in r.json()["error"]["message"]
        assert client.post("/chat", json=chat_body(max_tokens=1), headers=auth(key)).status_code == 200
        r = client.post("/chat", json=chat_body(max_tokens=1), headers=auth(key))
        assert r.status_code == 402
        assert r.json()["error"]["code"] == "budget_exceeded"
        assert r.headers["x-request-id"] == r.json()["error"]["request_id"]


def test_fallback_to_second_model(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        cfg = h.config.models["fast"]
        h.registry._models["fast"] = MockModel("fast", cfg, fail=UpstreamError("primary down", retryable=True))
        r = client.post("/chat", json=chat_body(stream=False), headers=auth(key))
        assert r.status_code == 200
        assert r.json()["model"] == "backup"
        assert r.json()["text"] == "Hello from mock"

        s = client.post("/chat", json=chat_body(), headers=auth(key))
        assert [e for e, _ in parse_sse(s.text)] == ["delta", "delta", "delta", "done"]

        # Every model fails before the first token: plain JSON 503.
        h.registry._models["backup"] = MockModel("backup", cfg, fail=UpstreamError("also down", retryable=True))
        r = client.post("/chat", json=chat_body(), headers=auth(key))
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "upstream_unavailable"
        assert "down" not in r.json()["error"]["message"]  # provider details stay in the server log
        rows = client.portal.call(h.store.usage, date(2000, 1, 1), "model")
    assert {row["model"]: row["requests"] for row in rows} == {"backup": 2}  # the all-failed request records no usage


def test_error_after_first_token_is_sse_error_event(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = MockModel(
            "fast",
            h.config.models["fast"],
            script=[Delta(text="Hel")],
            fail=UpstreamError("upstream request failed: ReadTimeout: slow", retryable=True, before_first_token=False),
        )
        r = client.post("/chat", json=chat_body(), headers=auth(key))
    assert r.status_code == 200
    events = parse_sse(r.text)
    assert [e for e, _ in events] == ["delta", "error"]
    assert events[0][1] == {"text": "Hel"}
    err = events[1][1]["error"]
    assert err["code"] == "timeout"
    assert err["request_id"] == r.headers["x-request-id"]


class _SlowModel(ModelBase):
    """Streams a token every 20 ms forever; records when its generator is closed."""

    def __init__(self, name, config):
        self.name, self.config = name, config
        self.closed_at: float | None = None

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        try:
            while True:
                yield Delta(text="tok ")
                await asyncio.sleep(0.02)
        finally:
            self.closed_at = time.perf_counter()


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_disconnect_cancels_upstream(tmp_path, spec_version):
    h = make(tmp_path)

    async def go() -> tuple[float, float]:
        async with h.lifespan():
            raw, _ = await create_key(h.store, "acme")
            slow = _SlowModel("fast", h.config.models["fast"])
            h.registry._models["fast"] = slow
            body = json.dumps(chat_body()).encode()
            disconnect = asyncio.Event()
            first_delta = asyncio.Event()
            sent_request = False

            async def receive():
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.body" and b"event: delta" in message.get("body", b""):
                    first_delta.set()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": spec_version},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/chat",
                "raw_path": b"/chat",
                "query_string": b"",
                "root_path": "",
                "headers": [
                    (b"authorization", f"Bearer {raw}".encode()),
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
                "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", 8000),
            }
            task = asyncio.create_task(h.app(scope, receive, send))
            await asyncio.wait_for(first_delta.wait(), 2)
            await asyncio.sleep(0.05)
            t_disconnect = time.perf_counter()
            disconnect.set()
            await asyncio.wait_for(task, 2)
            assert slow.closed_at is not None
            assert h.pipeline.active_streams == 0
            return t_disconnect, slow.closed_at

    t_disconnect, closed_at = asyncio.run(go())
    assert closed_at - t_disconnect < 0.1
    records = [r for r in read_events(h.root) if r["route"] == "/chat"]
    assert len(records) == 1 and records[0]["cancelled"] is True


def test_usage_row_written(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/chat", json=chat_body(stream=False), headers=auth(key))
        assert r.status_code == 200
        today = datetime.now(UTC).date()
        rows = client.portal.call(h.store.usage, today, "route")
        keys = client.portal.call(h.store.list_keys)
        spend = client.portal.call(h.store.spend, keys[0].id, today)
    assert rows == [
        {
            "route": "/chat",
            "requests": 1,
            "tokens_in": r.json()["usage"]["tokens_in"],
            "tokens_out": 3,
            "cost_usd": pytest.approx(r.json()["cost_usd"]),
            "units": 0.0,
            "cache_hits": 0,
            "saved_usd": 0.0,
        }
    ]
    assert spend == pytest.approx(r.json()["cost_usd"])


def test_event_record_written_without_prompt_text(tmp_path):
    # log_prompts = "off" stores no text; the default "redacted" stores PII-redacted text (tests/integration/
    # test_traces.py).
    h = make(tmp_path, '\n[storage]\nlog_prompts = "off"\n')
    secret_prompt = "my unique prompt 7f3a"
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/chat", json=chat_body(secret_prompt), headers=auth(key))
        keys = client.portal.call(h.store.list_keys)
    records = read_events(h.root)
    assert len(records) == 1
    rec = records[0]
    assert rec["request_id"] == r.headers["x-request-id"]
    for field in (
        "request_id", "ts", "tenant_id", "key_id", "route", "method", "model", "status", "error_code",
        "latency_ms", "ttft_ms", "tokens_in", "tokens_out", "tokens_cached", "cost_usd", "finish_reason", "cancelled",
    ):
        assert field in rec, field
    assert (rec["route"], rec["method"], rec["model"], rec["status"]) == ("/chat", "POST", "fast", 200)
    assert rec["key_id"] == keys[0].id and rec["cancelled"] is False and rec["tokens_out"] == 3
    assert "input" not in rec and "output" not in rec
    raw = (h.root / "epigram-data" / "events" / "0000000001.evlog").read_bytes()
    assert secret_prompt.encode() not in raw
    assert key.encode() not in raw


def test_event_record_includes_text_when_full(tmp_path):
    h = make(tmp_path, '\n[storage]\nlog_prompts = "full"\n')
    with TestClient(h.app) as client:
        key = h.key(client)
        client.post("/chat", json=chat_body("tell me"), headers=auth(key))
    (rec,) = read_events(h.root)
    assert rec["input"] == [{"role": "user", "content": "tell me"}]
    assert rec["output"] == "Hello from mock"


def test_accounting_failure_does_not_change_response(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        baseline = client.post("/chat", json=chat_body(), headers=auth(key))

        async def boom(*args, **kwargs):
            raise RuntimeError("disk full")

        def sink_boom(record):
            raise RuntimeError("sink broken")

        h.store.add_usage = boom
        h.budgets.record = boom
        h.limiter.correct_tokens = boom
        h.sink.write = sink_boom
        streamed = client.post("/chat", json=chat_body(), headers=auth(key))
        collected = client.post("/chat", json=chat_body(stream=False), headers=auth(key))

    def strip(events):
        return [(e, {k: v for k, v in d.items() if k != "request_id"}) for e, d in events]

    assert streamed.status_code == 200
    assert strip(parse_sse(streamed.text)) == strip(parse_sse(baseline.text))
    assert collected.status_code == 200 and collected.json()["text"] == "Hello from mock"


def test_x_request_id_header_everywhere(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        responses = [
            client.post("/chat", json=chat_body(), headers=auth(key)),
            client.post("/chat", json=chat_body(stream=False), headers=auth(key)),
            client.post("/chat", json={"messages": []}, headers=auth(key)),
            client.post("/chat", content=b"{not json", headers=auth(key)),
            client.post("/chat", json=chat_body()),
            client.get("/plain", headers=auth(key)),
            client.get("/plain"),
        ]
    statuses = [r.status_code for r in responses]
    assert statuses == [200, 200, 422, 422, 401, 200, 401]
    ids = [r.headers["x-request-id"] for r in responses]
    assert len(set(ids)) == len(ids)
    assert all(len(i) >= 24 for i in ids)
    assert responses[5].json() == {"tenant": "acme", "key_prefix": key[:10]}
    assert responses[2].json()["error"]["code"] == "invalid_request"
    assert "messages" in responses[2].json()["error"]["message"]


def test_body_too_large_422(tmp_path):
    h = make(tmp_path, "\n[server]\nmax_body_bytes = 200\n")
    big = chat_body("x" * 500)
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/chat", json=big, headers=auth(key))
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "invalid_request"

        def chunks():
            data = json.dumps(big).encode()
            for i in range(0, len(data), 64):
                yield data[i:i + 64]

        r2 = client.post("/chat", content=chunks(), headers=auth(key))  # no Content-Length
        assert r2.status_code == 422
        ok = client.post("/chat", json=chat_body(), headers=auth(key))
        assert ok.status_code == 200
