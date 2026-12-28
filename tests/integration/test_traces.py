"""Traces, ctx.trace and redacted records.

Real SQLite and real event-log files, mock models. Personal data here is synthetic only (example.com addresses and
`+62 812-0000-0000`-style numbers).
"""

from __future__ import annotations

import asyncio
import json
import re
import tomllib
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from _harness import BASE_TOML, CHAT_ROUTE, PipelineHarness, chat_body, parse_sse, read_events, write_app
from epigram import _core
from epigram.check.index import ProjectIndex
from epigram.check.stages import _f803
from epigram.config import ModelConfig, ProviderConfig
from epigram.errors import UpstreamError
from epigram.models.base import ModelBase
from epigram.models.mock import MockModel
from epigram.observe.trace import Trace, parse_traceparent
from epigram.runtime.auth import create_key
from epigram.storage.eventlog import EV_REQUEST
from epigram.types import Delta, Message
from starlette.testclient import TestClient

EMAIL = "user@example.com"
PHONE = "+62 812-0000-0000"
PII_PROMPT = f"please email me at {EMAIL} or call {PHONE} today"
HEX32 = re.compile(r"[0-9a-f]{32}")
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"

LIMITS = """
[limits.tight]
requests_per_min = 1

[limits.poor]
budget_usd_per_day = 0.000001
"""

PLAIN_ROUTE = """
from epigram import Context


async def get(ctx: Context):
    return {"trace_id": ctx.trace.trace_id}
"""

SPANS_ROUTE = """
from epigram import Context


async def get(ctx: Context):
    with ctx.trace.span("kb.lookup", source="faq") as span:
        with ctx.trace.span("kb.rank"):
            pass
        span.set(hits=3)
        await ctx.models["fast"].complete([])
    return {"ok": True}
"""

ATTRS_ROUTE = f"""
from epigram import Context


async def get(ctx: Context):
    with ctx.trace.span("lookup", query="find {EMAIL}", hits=2, ratio=0.5, cached=True) as span:
        span.error("no match for {PHONE}")
    return {{"ok": True}}
"""

MANY_ROUTE = """
from epigram import Context


async def get(ctx: Context):
    for n in range(20):
        with ctx.trace.span("step", n=n):
            pass
    return {"ok": True}
"""

UNSAFE_ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast", unsafe_public=True, unsafe_no_limits=True, unsafe_no_budget=True)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


def make(tmp_path, extra_toml: str = "", files: dict[str, str] | None = None, policy: str = "") -> PipelineHarness:
    routes = {"app/routes/chat.py": CHAT_ROUTE, "app/routes/plain.py": PLAIN_ROUTE, **(files or {})}
    toml = BASE_TOML + LIMITS + (f"\n[policy]\n{policy}\n" if policy else "") + extra_toml
    return PipelineHarness(write_app(tmp_path / "proj", toml, routes))


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def evlog_bytes(h: PipelineHarness) -> bytes:
    return b"".join(p.read_bytes() for p in sorted((h.root / "epigram-data" / "events").glob("*.evlog")))


def names(rec: dict[str, Any]) -> list[str]:
    return [s["name"] for s in rec["trace"]["spans"]]


def span(rec: dict[str, Any], name: str, n: int = 0) -> dict[str, Any]:
    return [s for s in rec["trace"]["spans"] if s["name"] == name][n]


def check_shape(rec: dict[str, Any]) -> None:
    """Every record carries a well-formed trace: root first, parents earlier, required fields."""
    tr = rec["trace"]
    assert HEX32.fullmatch(tr["trace_id"])
    assert isinstance(tr["dropped"], int)
    spans = tr["spans"]
    assert spans[0]["name"] == "epigram.request" and spans[0]["parent"] is None and spans[0]["i"] == 0
    for i, s in enumerate(spans):
        assert set(s) == {"i", "parent", "name", "start_ms", "dur_ms", "status", "attrs"}
        assert s["i"] == i and s["status"] in {"ok", "error", "skipped"}
        assert s["dur_ms"] >= 0 and s["start_ms"] >= 0
        if i:
            assert s["parent"] is not None and 0 <= s["parent"] < i


class _Slow(ModelBase):
    def __init__(self, name, config, first_s: float = 0.0, every_s: float = 0.02):
        self.name, self.config = name, config
        self.first_s, self.every_s = first_s, every_s

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        await asyncio.sleep(self.first_s)
        while True:
            yield Delta(text="tok ")
            await asyncio.sleep(self.every_s)


def _disconnect_before_first_token(h: PipelineHarness) -> None:
    """Raw ASGI call: the client goes away while the model is still silent (499)."""

    async def go() -> None:
        async with h.lifespan():
            raw, _ = await create_key(h.store, "acme")
            h.registry._models["fast"] = _Slow("fast", h.config.models["fast"], first_s=5.0)
            body = json.dumps(chat_body()).encode()
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await asyncio.sleep(0.05)
                return {"type": "http.disconnect"}

            async def send(message):
                pass

            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
                "method": "POST", "scheme": "http", "path": "/chat", "raw_path": b"/chat", "query_string": b"",
                "root_path": "", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8000),
                "headers": [
                    (b"authorization", f"Bearer {raw}".encode()), (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
            await asyncio.wait_for(h.app(scope, receive, send), 3)

    asyncio.run(go())


PIPELINE_OK = ["epigram.request", "epigram.auth", "epigram.body", "epigram.policy", "epigram.limits", "epigram.budget",
               "epigram.handler", "epigram.stream", "epigram.model", "epigram.account"]


def test_trace_complete_matrix(tmp_path):
    h = make(tmp_path, "\n[server]\nmax_body_bytes = 4000\n", policy="max_messages = 2\nrequest_timeout_s = 0.3")
    cfg = h.config.models["fast"]
    with TestClient(h.app) as client:
        key = h.key(client)
        tight = h.key(client, limits="tight")
        poor = h.key(client, limits="poor")
        statuses = []
        statuses.append(client.post("/chat", json=chat_body(), headers=auth(key)).status_code)  # 200 SSE
        statuses.append(client.post("/chat", json=chat_body(stream=False), headers=auth(key)).status_code)  # 200 JSON
        statuses.append(client.post("/chat", json=chat_body()).status_code)  # 401
        three = {"messages": [{"role": "user", "content": "x"}] * 3}
        statuses.append(client.post("/chat", json=three, headers=auth(key)).status_code)  # 413
        statuses.append(client.post("/chat", json={"messages": []}, headers=auth(key)).status_code)  # 422
        client.post("/chat", json=chat_body(), headers=auth(tight))
        statuses.append(client.post("/chat", json=chat_body(), headers=auth(tight)).status_code)  # 429
        statuses.append(client.post("/chat", json=chat_body(), headers=auth(poor)).status_code)  # 402
        h.registry._models["fast"] = _Slow("fast", cfg, first_s=2.0)
        statuses.append(client.post("/chat", json=chat_body(stream=False), headers=auth(key)).status_code)  # 504
        h.registry._models["fast"] = MockModel("fast", cfg, fail=UpstreamError("primary down", retryable=True))
        statuses.append(client.post("/chat", json=chat_body(stream=False), headers=auth(key)).status_code)  # fallback
        h.registry._models["fast"] = MockModel(
            "fast", cfg, script=[Delta(text="Hel")],
            fail=UpstreamError("upstream request failed: ReadTimeout: slow", retryable=True, before_first_token=False),
        )
        r = client.post("/chat", json=chat_body(), headers=auth(key))  # error after first token
        statuses.append(r.status_code)
        assert [e for e, _ in parse_sse(r.text)] == ["delta", "error"]
        statuses.append(client.get("/plain", headers=auth(key)).status_code)  # plain route
    assert statuses == [200, 200, 401, 413, 422, 429, 402, 504, 200, 200, 200]
    _disconnect_before_first_token(h)  # 499

    recs = read_events(h.root)
    for rec in recs:
        check_shape(rec)
    sse, js, r401, r413, r422, _, r429, r402, r504, fb, mid, plain, r499 = recs
    assert names(sse) == PIPELINE_OK and names(js) == PIPELINE_OK
    for rec in (sse, js):
        assert all(s["status"] == "ok" for s in rec["trace"]["spans"])
        assert span(rec, "epigram.model")["parent"] == names(rec).index("epigram.stream")
        m = span(rec, "epigram.model")["attrs"]
        assert m["model"] == "fast" and m["attempt"] == 1 and m["outcome"] == "ok" and m["key_source"] == "env"
        assert m["ttft_ms"] >= 0
    assert sse["key_source"] == "env"
    assert names(r401) == ["epigram.request", "epigram.auth"]
    assert span(r401, "epigram.auth")["status"] == "error" and span(r401, "epigram.request")["status"] == "error"
    assert names(r413)[-1] == "epigram.policy" and span(r413, "epigram.policy")["status"] == "error"
    assert names(r422)[-1] == "epigram.body" and span(r422, "epigram.body")["status"] == "error"
    assert names(r429)[-1] == "epigram.limits" and span(r429, "epigram.limits")["status"] == "error"
    assert names(r402)[-1] == "epigram.budget" and span(r402, "epigram.budget")["status"] == "error"
    assert r504["status"] == 504 and span(r504, "epigram.stream")["status"] == "error"
    assert span(r504, "epigram.model")["attrs"]["outcome"] == "cancelled"
    attempts = [s["attrs"] for s in fb["trace"]["spans"] if s["name"] == "epigram.model"]
    assert [(a["model"], a["attempt"], a["outcome"]) for a in attempts] == [("fast", 1, "error"), ("backup", 2, "ok")]
    assert span(fb, "epigram.request")["status"] == "ok"
    assert mid["error_code"] == "timeout"
    assert span(mid, "epigram.model")["status"] == "error" and span(mid, "epigram.stream")["status"] == "error"
    assert span(mid, "epigram.request")["status"] == "error"
    assert names(plain) == ["epigram.request", "epigram.auth", "epigram.limits", "epigram.handler"]
    assert r499["status"] == 499 and r499["cancelled"] is True
    assert span(r499, "epigram.request")["status"] == "error" and span(r499, "epigram.stream")["status"] == "error"


def test_custom_span_nested_under_handler(tmp_path):
    h = make(tmp_path, files={"app/routes/spans.py": SPANS_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        assert client.get("/spans", headers=auth(key)).status_code == 200
    (rec,) = read_events(h.root)
    check_shape(rec)
    n = names(rec)
    handler, lookup, rank = n.index("epigram.handler"), n.index("kb.lookup"), n.index("kb.rank")
    model = n.index("epigram.model")
    spans = rec["trace"]["spans"]
    assert spans[lookup]["parent"] == handler
    assert spans[rank]["parent"] == lookup
    assert spans[model]["parent"] == lookup  # a model call inside a custom span nests under it
    assert spans[lookup]["attrs"] == {"source": "faq", "hits": 3}


def test_reserved_prefix_rejected():
    tr = Trace()
    with pytest.raises(ValueError, match="reserved"):
        tr.span("epigram.mine")
    for bad in ("", "Upper", "has space", "x" * 65, "slash/name"):
        with pytest.raises(ValueError):
            tr.span(bad)
    with pytest.raises(TypeError):
        tr.span("ok", bad=[1])
    with tr.span("a.b-c_1", n=1) as s, pytest.raises(TypeError):
        s.set(obj=object())
    assert HEX32.fullmatch(tr.trace_id)


def test_span_limit_counts_dropped(tmp_path):
    h = make(tmp_path, "\n[observe]\nmax_spans = 5\n", files={"app/routes/many.py": MANY_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        assert client.get("/many", headers=auth(key)).status_code == 200
    (rec,) = read_events(h.root)
    check_shape(rec)
    # request, auth, limits, handler, then 1 of the 20 custom spans fits
    assert len(rec["trace"]["spans"]) == 5
    assert rec["trace"]["dropped"] == 19
    assert "epigram_trace_spans_dropped_total 19" in h.metrics.render()


def test_unsafe_step_marked_skipped(tmp_path):
    h = make(tmp_path, files={"app/routes/open.py": UNSAFE_ROUTE})
    with TestClient(h.app) as client:
        assert client.post("/open", json=chat_body()).status_code == 200
    (rec,) = read_events(h.root)
    check_shape(rec)
    for name, reason in (("epigram.auth", "unsafe_public"), ("epigram.limits", "unsafe_no_limits"),
                         ("epigram.budget", "unsafe_no_budget")):
        s = span(rec, name)
        assert s["status"] == "skipped" and s["attrs"] == {"reason": reason} and s["dur_ms"] == 0


def _echo(h: PipelineHarness, text: str) -> None:
    """The primary model answers with `text` in several deltas (so output redaction is tested across tokens)."""
    words = text.split(" ")
    script = [Delta(text=w + (" " if i < len(words) - 1 else "")) for i, w in enumerate(words)]
    h.registry._models["fast"] = MockModel("fast", h.config.models["fast"], script=[*script, Delta(finish_reason="stop")])


def test_redacted_mode_stores_redacted_text(tmp_path):
    h = make(tmp_path)  # log_prompts defaults to "redacted"
    with TestClient(h.app) as client:
        key = h.key(client)
        _echo(h, f"I will write to {EMAIL} soon")
        r = client.post("/chat", json=chat_body(PII_PROMPT), headers=auth(key))
        assert EMAIL in r.text  # the response itself is never redacted
    (rec,) = read_events(h.root)
    assert rec["input"] == [{"role": "user", "content": "please email me at <EMAIL> or call <PHONE> today"}]
    assert rec["output"] == "I will write to <EMAIL> soon"
    assert rec["pii"] == {"email": 2, "phone": 1}
    raw = evlog_bytes(h)
    assert EMAIL.encode() not in raw and PHONE.encode() not in raw
    assert 'epigram_pii_redactions_total{kind="email"} 2' in h.metrics.render()


def test_redacted_text_stored(tmp_path):
    """Plan name: generate and embed inputs are redacted too, and `[pii] detectors` limits what is redacted."""
    gen = 'from epigram import Generate, Context, generate, stream\n\n\n@generate(model="fast")\n' \
          'async def post(req: Generate, ctx: Context) -> stream[str]:\n' \
          '    return ctx.model.stream([])\n'
    h = make(tmp_path, '\n[pii]\ndetectors = ["email"]\n', files={"app/routes/gen.py": gen})
    with TestClient(h.app) as client:
        key = h.key(client)
        assert client.post("/gen", json={"prompt": PII_PROMPT}, headers=auth(key)).status_code == 200
    (rec,) = read_events(h.root)
    assert rec["input"] == f"please email me at <EMAIL> or call {PHONE} today"  # phone detector off
    assert rec["pii"] == {"email": 1}


def test_redaction_once_per_record_not_per_token(tmp_path, monkeypatch):
    from epigram import pii

    calls = []
    real = pii.redact

    def counting(text, kinds=None):
        calls.append(len(text))
        return real(text, kinds)

    monkeypatch.setattr(pii, "redact", counting)
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        _echo(h, " ".join(["word"] * 300))
        r = client.post("/chat", json=chat_body("hello"), headers=auth(key))
    assert len([e for e, _ in parse_sse(r.text) if e == "delta"]) >= 1
    assert len(calls) == 2  # one input message and the whole output, after the stream ended


def test_attrs_redacted(tmp_path):
    for mode in ("redacted", "full", "off"):
        h = make(tmp_path / mode, f'\n[storage]\nlog_prompts = "{mode}"\n', files={"app/routes/attrs.py": ATTRS_ROUTE})
        with TestClient(h.app) as client:
            key = h.key(client)
            assert client.get("/attrs", headers=auth(key)).status_code == 200
        (rec,) = read_events(h.root)
        s = span(rec, "lookup")
        assert s["status"] == "error"
        numbers = {"hits": 2, "ratio": 0.5, "cached": True}
        if mode == "redacted":
            assert s["attrs"] == {**numbers, "query": "find <EMAIL>", "error": "no match for <PHONE>"}
            assert rec["pii"] == {"email": 1, "phone": 1}
        elif mode == "full":
            assert s["attrs"] == {**numbers, "query": f"find {EMAIL}", "error": f"no match for {PHONE}"}
            assert "pii" not in rec
        else:
            assert s["attrs"] == numbers
            assert "pii" not in rec
            assert EMAIL.encode() not in evlog_bytes(h) and PHONE.encode() not in evlog_bytes(h)


def test_full_mode_dev_only_warning_unchanged(tmp_path):
    h = make(tmp_path, '\n[storage]\nlog_prompts = "full"\n')
    with TestClient(h.app) as client:
        key = h.key(client)
        _echo(h, f"mail {EMAIL}")
        client.post("/chat", json=chat_body(PII_PROMPT), headers=auth(key))
    (rec,) = read_events(h.root)
    assert rec["input"] == [{"role": "user", "content": PII_PROMPT}]  # raw text: dev only
    assert rec["output"] == f"mail {EMAIL}"
    assert "pii" not in rec
    # F803 still flags "full" outside the dev profile, and not under [profile.dev.storage]
    for text, expected in (
        ('[storage]\nlog_prompts = "full"\n', 1),
        ('[profile.prod.storage]\nlog_prompts = "full"\n', 1),
        ('[profile.dev.storage]\nlog_prompts = "full"\n', 0),
    ):
        index = ProjectIndex(root=tmp_path, files={}, toml=tomllib.loads(text), toml_text=text)
        found = _f803(index)
        assert len(found) == expected and all(d.code == "F803" for d in found)


def test_off_mode_stores_nothing(tmp_path):
    h = make(tmp_path, '\n[storage]\nlog_prompts = "off"\n')
    with TestClient(h.app) as client:
        key = h.key(client)
        _echo(h, f"mail {EMAIL}")
        client.post("/chat", json=chat_body(PII_PROMPT), headers=auth(key))
    (rec,) = read_events(h.root)
    assert "input" not in rec and "output" not in rec and "pii" not in rec
    raw = evlog_bytes(h)
    assert b"please email" not in raw and EMAIL.encode() not in raw and PHONE.encode() not in raw
    check_shape(rec)  # the trace is still stored


def test_traceparent_accepted_and_propagated(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.get("/plain", headers={**auth(key), "traceparent": TRACEPARENT})
        assert r.json()["trace_id"] == TRACE_ID  # ctx.trace carries the caller's trace id
        client.post("/chat", json=chat_body(), headers={**auth(key), "traceparent": TRACEPARENT})
        bad = client.get("/plain", headers={**auth(key), "traceparent": "00-" + "0" * 32 + "-00f067aa0ba902b7-01"})
        none = client.get("/plain", headers=auth(key))
    assert bad.json()["trace_id"] != "0" * 32 and HEX32.fullmatch(bad.json()["trace_id"])
    assert none.json()["trace_id"] != TRACE_ID
    recs = read_events(h.root)
    assert [rec["trace"]["trace_id"] for rec in recs[:2]] == [TRACE_ID, TRACE_ID]
    assert recs[2]["trace"]["trace_id"] == bad.json()["trace_id"]
    # parser edge cases (W3C trace context)
    assert parse_traceparent(TRACEPARENT) == TRACE_ID
    assert parse_traceparent(f"01-{TRACE_ID}-00f067aa0ba902b7-01-extra") == TRACE_ID
    for value in (None, "", f"ff-{TRACE_ID}-00f067aa0ba902b7-01", f"00-{TRACE_ID}-{'0' * 16}-01",
                  f"00-{TRACE_ID.upper()}-00f067aa0ba902b7-01", f"00-{TRACE_ID}-00f067aa0ba902b7-01-x", "garbage"):
        assert parse_traceparent(value) is None, value


def test_traceparent_accepted_not_forwarded(tmp_path):
    from epigram.models.openai_compat import OpenAICompatModel

    stream_body = (
        b'data: {"choices":[{"delta":{"content":"Hi"},"index":0}]}\n\n'
        b'data: {"choices":[{"delta":{},"index":0,"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream_body)

    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        cfg = ModelConfig(provider="openai", name="<model-id>", price_in_per_mtok=1.0, price_out_per_mtok=2.0)
        prov = ProviderConfig(base_url="https://example.test/v1")
        h.registry.override("fast", OpenAICompatModel("fast", cfg, prov, http))
        r = client.post("/chat", json=chat_body(stream=False), headers={**auth(key), "traceparent": TRACEPARENT})
        assert r.status_code == 200 and r.json()["text"] == "Hi"
        client.portal.call(http.aclose)
    assert len(seen) == 1
    assert "traceparent" not in seen[0].headers and "tracestate" not in seen[0].headers
    assert TRACE_ID not in json.dumps(dict(seen[0].headers)) + seen[0].content.decode()
    (rec,) = read_events(h.root)
    assert rec["trace"]["trace_id"] == TRACE_ID


def test_trace_inline_in_record_atomic(tmp_path):
    h = make(tmp_path)
    with TestClient(h.app) as client:
        key = h.key(client)
        ids = [client.post("/chat", json=chat_body(), headers=auth(key)).headers["x-request-id"] for _ in range(3)]
        ids.append(client.get("/plain", headers=auth(key)).headers["x-request-id"])
    raw = list(_core.EventLogReader.open(str(h.root / "epigram-data" / "events")))
    assert [r[0] for r in raw] == [EV_REQUEST] * 4  # no separate trace records: one record per request
    recs = [json.loads(r[1]) for r in raw]
    assert [rec["request_id"] for rec in recs] == ids
    for rec in recs:
        check_shape(rec)
    assert len({rec["trace"]["trace_id"] for rec in recs}) == 4


def test_request_records_plan_metrics(tmp_path):
    """The pipeline's call sites for the metric series of `epigram.runtime.metrics`."""
    h = make(tmp_path, policy="max_messages = 1")
    with TestClient(h.app) as client:
        key = h.key(client)
        cfg = h.config.models["fast"]
        h.registry._models["fast"] = MockModel("fast", cfg, fail=UpstreamError("primary down", retryable=True))
        assert client.post("/chat", json=chat_body(PII_PROMPT), headers=auth(key)).status_code == 200
        two = {"messages": [{"role": "user", "content": "x"}] * 2}
        assert client.post("/chat", json=two, headers=auth(key)).status_code == 413
    text = h.metrics.render()
    for line in (
        'epigram_model_requests_total{model="fast",outcome="error",canary="false"} 1',
        'epigram_model_requests_total{model="backup",outcome="ok",canary="false"} 1',
        'epigram_fallbacks_total{route="/chat",from_model="fast",to_model="backup"} 1',
        'epigram_model_key_source_total{model="backup",key_source="env"} 1',
        'epigram_model_latency_seconds_count{model="backup"} 1',
        'epigram_ttft_seconds_count{model="backup"} 1',
        'epigram_errors_total{route="/chat",code="input_too_large"} 1',
        'epigram_policy_rejections_total{route="/chat",reason="input_too_large"} 1',
        'epigram_pii_redactions_total{kind="email"} 1',
        'epigram_pii_redactions_total{kind="phone"} 1',
    ):
        assert line in text, line


def test_detached_context_trace():
    """A Context built outside the pipeline still has a usable (never stored) trace."""
    from epigram.context import Context

    ctx = Context("r1", None, None, None, {})  # type: ignore[arg-type]
    with ctx.trace.span("work") as s:
        s.set(n=1)
    assert HEX32.fullmatch(ctx.trace.trace_id)
    assert ctx.trace.record()["spans"][0]["parent"] is None
