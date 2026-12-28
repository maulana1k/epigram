"""Token counts and cost in the OTLP export: what a local collector gets, against the request record."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from typing import Any

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, read_events, write_app
from epigram import Epigram
from epigram.errors import UpstreamError
from epigram.guard.classifier import CATEGORIES
from epigram.models.mock import MockModel
from epigram.observe.otlp import record_to_spans
from epigram.runtime.auth import create_key
from epigram.types import Delta, Prediction, Usage
from starlette.testclient import TestClient
from test_otlp import Collector, attr, record

IN, OUT, COST = "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "epigram.cost_usd"
ESTIMATED = "epigram.usage_estimated"

PREDICT = """
from pydantic import BaseModel
from epigram import Context, predict


class Doc(BaseModel):
    text: str


@predict("scan", input=Doc, output=Doc)
async def post(req: Doc, ctx: Context) -> Doc:
    await ctx.model.predict(req.model_dump())
    return Doc(**(await ctx.model.predict(req.model_dump())).output)
"""
SCAN = """
[providers.vision]
base_url = "https://example.test/v1"
protocol = "http"

[models.scan]
provider = "vision"
endpoint = "/scan"
price_per_call = 0.25
"""


def usage(tokens_in: int, tokens_out: int, **kw: Any) -> list[Delta]:
    return [Delta(text="Hi"), Delta(finish_reason="stop", usage=Usage(tokens_in=tokens_in, tokens_out=tokens_out, **kw))]


def num(span: dict, key: str) -> float | None:
    """The value of a number attribute. Tokens must be OTLP integers (decimal strings) and costs doubles."""
    value = attr(span, key)
    if value is None:
        return None
    if key.endswith("cost_usd"):
        assert list(value) == ["doubleValue"] and type(value["doubleValue"]) is float
        return value["doubleValue"]
    assert list(value) == ["intValue"] and isinstance(value["intValue"], str)
    return int(value["intValue"])


class Rig:
    def __init__(self, app: Epigram, client: TestClient, key: str):
        self.app, self.client, self.key = app, client, key
        self.spans: list[dict] = []
        self.records: list[dict] = []

    def script(self, name: str, script: list[Delta] | None, **kw: Any) -> None:
        self.app.registry.override(name, MockModel(name, self.app.config.models[name], script=script, **kw))

    def post(self, path: str = "/chat", body: Any = None, **extra: Any) -> Any:
        return self.client.post(path, json=body or chat_body(**extra), headers={"authorization": f"Bearer {self.key}"})

    @property
    def models(self) -> list[dict]:
        return [s for s in self.spans if s["name"] == "epigram.model"]

    @property
    def root(self) -> dict:
        (root,) = [s for s in self.spans if s["name"] == "epigram.request"]
        return root

    def total(self, key: str) -> float:
        return sum(num(s, key) or 0 for s in self.models)

    def check(self) -> dict:
        """The sums over the model spans, the root's totals and the record are the same."""
        (rec,) = self.records
        assert (self.total(IN), self.total(OUT)) == (rec["tokens_in"], rec["tokens_out"])
        assert self.total(COST) == pytest.approx(rec["cost_usd"])
        self.check_root()
        return rec

    def check_root(self) -> None:
        (rec,) = self.records
        assert [num(self.root, f"epigram.request.{k}") for k in ("tokens_in", "tokens_out", "cost_usd")] == [
            rec["tokens_in"], rec["tokens_out"], rec["cost_usd"]]


@pytest.fixture
def rig(tmp_path):
    @contextmanager
    def make(route: str = CHAT_ROUTE, toml: str = "", path: str = "app/routes/chat.py"):
        c = Collector()
        root = write_app(tmp_path / "proj", BASE_TOML + toml + f'\n[observe.otlp]\nendpoint = "{c.url}"\n', {path: route})
        app = Epigram(root, profile="test")
        try:
            with TestClient(app.asgi()) as client:
                r = Rig(app, client, client.portal.call(create_key, app.store, "acme", "api")[0])
                yield r
            r.spans, r.records = c.spans(), read_events(root)
        finally:
            c.close()
        # No other span has token counts, and the stored records know nothing of the export's names.
        assert not [s for s in r.spans if s["name"] != "epigram.model" and "gen_ai." in json.dumps(s)]
        stored = json.dumps(r.records)
        assert "gen_ai." not in stored and "epigram.cost_usd" not in stored and "usage_estimated" not in stored
        assert all(set(rec["trace"]) == {"trace_id", "dropped", "spans"} for rec in r.records)

    return make


@pytest.mark.parametrize("stream", [True, False])
def test_reported_usage(rig, stream):
    with rig() as r:
        r.script("fast", usage(120, 30, tokens_cached=100))
        assert r.post(stream=stream).status_code == 200
    (m,) = r.models
    assert attr(m, IN) == {"intValue": "120"}  # cached input tokens are part of the input
    assert attr(m, OUT) == {"intValue": "30"} and attr(m, ESTIMATED) is None
    assert r.check()["tokens_cached"] == 100


def test_fallback_counts_the_model_that_served(rig):
    with rig() as r:
        r.script("fast", None, fail=UpstreamError("down", retryable=True))
        r.script("backup", usage(7, 3))
        assert r.post(stream=False).status_code == 200
    failed, served = r.models
    assert [attr(failed, k) for k in (IN, OUT, COST, ESTIMATED)] == [None] * 4
    assert (num(served, IN), num(served, OUT)) == (7, 3)
    r.check()


def test_canary(rig):
    canary = '\n[models.main]\nprovider = "mock"\ncanary = "fast"\ncanary_weight = 1.0\nprice_in_per_mtok = 1.0\nprice_out_per_mtok = 1.0\n'
    with rig(CHAT_ROUTE.replace('"fast"', '"main"'), canary) as r:
        r.script("fast", usage(7, 3))
        assert r.post(stream=False).status_code == 200
    (m,) = r.models
    assert attr(m, "canary") == {"boolValue": True} and num(m, IN) == 7
    r.check()


def test_cut_off_stream_is_estimated(rig):
    with rig() as r:
        r.script("fast", [Delta(text="Hello there")], fail=UpstreamError("cut", retryable=True, before_first_token=False))
        assert "event: error" in r.post().text
    (m,) = r.models
    assert attr(m, ESTIMATED) == {"boolValue": True} and num(m, OUT) > 0
    r.check()


def test_cancelled_before_the_first_token_is_estimated(rig):
    with rig(toml="\n[policy]\nrequest_timeout_s = 0.2\n") as r:
        r.script("fast", usage(7, 3), delay_s=5)
        assert r.post().status_code == 504
    (m,) = r.models
    assert attr(m, "outcome") == {"stringValue": "cancelled"} and attr(m, ESTIMATED) == {"boolValue": True}
    assert num(m, IN) > 0 and num(m, OUT) == 0
    r.check()


def test_failed_call_has_no_usage(rig):
    with rig() as r:
        for name in ("fast", "backup"):
            r.script(name, None, fail=UpstreamError("down", retryable=True))
        assert r.post(stream=False).status_code == 503
    assert len(r.models) == 2 and all(attr(m, k) is None for m in r.models for k in (IN, OUT, COST))
    r.check()


def test_cache_hit_has_no_model_span(rig):
    route = CHAT_ROUTE.replace("import Chat", "import cache, Chat").replace('@chat(model="fast")', '@chat(model="fast")\n@cache(ttl="1h")')
    with rig(route) as r:
        r.script("fast", usage(7, 3))
        body = chat_body(stream=False, temperature=0)
        assert [r.post(body=body).status_code for _ in range(2)] == [200, 200]
    assert [rec["cache"] for rec in r.records] == ["miss", "exact"]
    (m,) = r.models
    assert num(m, IN) == 7
    roots = [s for s in r.spans if s["name"] == "epigram.request"]
    assert [num(s, "epigram.request.tokens_in") for s in roots] == [7, 0] and num(roots[1], "epigram.request.cost_usd") == 0.0


class Scan(MockModel):
    async def predict(self, inputs, **opts):
        return Prediction(output=inputs, usage=Usage(tokens_in=0, tokens_out=0), model=self.name, cost_usd=0.25)


def test_predict_model_without_tokens_has_cost_only(rig):
    with rig(PREDICT, SCAN, "app/routes/scan.py") as r:
        r.app.registry.override("scan", Scan("scan", r.app.config.models["scan"]))
        assert r.post("/scan", {"text": "x"}).status_code == 200
    assert len(r.models) == 2
    for m in r.models:
        assert attr(m, IN) is None and attr(m, OUT) is None and num(m, COST) == 0.25
    assert r.check()["cost_usd"] == 0.5


class Echo(MockModel):
    """Uses as many input tokens as the message says, and as many hundredths of a second."""

    async def stream(self, messages, **opts):  # type: ignore[override]
        n = int(messages[-1].content)
        await asyncio.sleep(n / 100)
        for d in usage(n, 1):
            yield d


def test_metered_calls_have_their_own_usage(rig):
    """Calls of `ctx.models` at the same time, also of the route's own model: each span has the usage of its call. The
    record, and so the root, has their sum."""
    route = """
        import asyncio
        from epigram import Chat, Context, Message, chat


        @chat(model="fast")
        async def post(req: Chat, ctx: Context):
            own = await ctx.model.complete(req.messages)
            await asyncio.gather(*(ctx.models["fast"].complete([Message(role="user", content=n)]) for n in "531"))
            return own
    """
    with rig(route) as r:
        r.app.registry.override("fast", Echo("fast", r.app.config.models["fast"]))
        assert r.post(body=chat_body("2", stream=False)).status_code == 200
    assert [num(m, IN) for m in r.models] == [2, 5, 3, 1]
    assert r.check()["tokens_in"] == 11


def test_two_calls_of_the_routes_model_have_their_own_usage(rig):
    route = CHAT_ROUTE.replace("    return", "    await ctx.model.complete(req.messages)\n    return")
    with rig(route) as r:
        r.script("fast", usage(7, 3))
        assert r.post(stream=False).status_code == 200
    assert [num(m, IN) for m in r.models] == [7, 7]
    r.check()


def test_guard_and_schema_retry_calls_have_usage(rig):
    route = """
        from pydantic import BaseModel
        from epigram import Chat, Context, chat, guard, stream


        class Answer(BaseModel):
            answer: str


        @chat(model="fast")
        @guard.input(moderation="block")
        @guard.output(schema=Answer, on_fail="retry:1")
        async def post(req: Chat, ctx: Context) -> stream[str]:
            return ctx.model.stream(req.messages)
    """

    class Safe(MockModel):
        async def predict(self, inputs, **opts):
            return Prediction(output={"scores": dict.fromkeys(CATEGORIES, 0.0)}, usage=Usage(tokens_in=0, tokens_out=0),
                              model=self.name, cost_usd=0.25)

    class Flaky(MockModel):
        calls = 0

        async def stream(self, messages, **opts):  # type: ignore[override]
            self.calls += 1
            yield Delta(text="no json" if self.calls == 1 else '{"answer": "yes"}')
            yield Delta(finish_reason="stop", usage=Usage(tokens_in=10 * self.calls, tokens_out=self.calls))

    with rig(route, SCAN + '\n[guard.classifier]\nmodel = "scan"\nformat = "scores"\n') as r:
        r.app.registry.override("scan", Safe("scan", r.app.config.models["scan"]))
        r.app.registry.override("fast", Flaky("fast", r.app.config.models["fast"]))
        res = r.post(stream=False)
        assert res.status_code == 200, res.text
    assert [attr(m, "reason") for m in r.models] == [{"stringValue": "guard"}, None, {"stringValue": "schema_retry"}]
    assert [(num(m, IN), num(m, OUT)) for m in r.models] == [(None, None), (10, 1), (20, 2)]
    assert num(r.models[0], COST) == 0.25  # the safety model's call is not in the record
    assert r.records[0]["cost_usd"] == pytest.approx(r.total(COST) - 0.25) and r.records[0]["tokens_in"] == 30
    r.check_root()


def test_eval_call_has_usage(tmp_path):
    from epigram.evals.runner import _Calls, _Spend

    c = Collector()
    toml = BASE_TOML + f'\n[observe.otlp]\nendpoint = "{c.url}"\n'
    app = Epigram(write_app(tmp_path / "proj", toml, {"app/routes/chat.py": CHAT_ROUTE}), profile="test")
    try:
        with TestClient(app.asgi()) as client:
            suite = type("Suite", (), {"name": "demo"})()
            app.registry.override("fast", MockModel("fast", app.config.models["fast"], script=usage(7, 3)))
            from epigram.types import Message

            client.portal.call(_Calls(app, suite, _Spend(1000.0), False).complete, "fast",
                               [Message(role="user", content="hi")])
        (m,) = [s for s in c.spans() if s["name"] == "epigram.model"]
        (rec,) = read_events(tmp_path / "proj")
        assert (num(m, IN), num(m, OUT), num(m, COST)) == (rec["tokens_in"], rec["tokens_out"], rec["cost_usd"])
        assert rec["tokens_in"] == 7
    finally:
        c.close()


def test_record_without_usage_exports_as_before():
    spans = record_to_spans(record(1))
    assert "gen_ai." not in json.dumps(spans) and "cost_usd" not in json.dumps(spans)
