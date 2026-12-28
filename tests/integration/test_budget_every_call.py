"""Every model call a handler makes is reserved before it runs and charged once after it (real SQLite and event log)."""

from __future__ import annotations

import asyncio
import textwrap
import time
from typing import Any

import httpx
import pytest
from _harness import PipelineHarness, parse_sse, read_events, write_app
from epigram.errors import UpstreamError
from epigram.models.mock import MockModel
from epigram.runtime.auth import create_key
from epigram.types import Delta, Prediction, Usage
from starlette.testclient import TestClient

# $1 per token in, $2 per token out, one token per 4 characters: costs are easy to count.
TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1000000.0
price_out_per_mtok = 2000000.0
chars_per_token = 4.0
max_tokens = 10
fallback = ["backup"]

[models.backup]
provider = "mock"
price_in_per_mtok = 1000000.0
price_out_per_mtok = 2000000.0
chars_per_token = 4.0
max_tokens = 10

[models.big]
provider = "mock"
price_in_per_mtok = 10000000.0
price_out_per_mtok = 20000000.0
chars_per_token = 4.0
max_tokens = 10

[providers.api]
base_url = "https://example.test/v1"
protocol = "http"

[models.scan]
provider = "api"
endpoint = "/scan"
price_per_call = 30.0

[limits.default]
requests_per_min = 100000
tokens_per_min = 1000000
budget_usd_per_day = {budget}
budget_usd_per_month = 1000000.0
"""

ROUTE = """
import asyncio
from pydantic import BaseModel
from epigram import Chat, Context, Message, chat, guard, stream

KEPT = []


def says(text):
    return [Message(role="user", content=text)]


class Answer(BaseModel):
    answer: str


@chat(model="fast")
{deco}
async def post(req: Chat, ctx: Context):
{body}
"""
LONG = "word " * 80  # 400 characters, 100 tokens
HI = {"messages": [{"role": "user", "content": "hihihihi"}], "stream": False}  # 2 tokens: the hold is 2 + 2 * 10


class Counting(MockModel):
    """Answers "okay" and reports `tokens_in` and `tokens_out`, unless told to do something else."""

    tokens_in, tokens_out = 5, 1
    script: list[Any] | None = None  # deltas, or an exception to raise
    wait = 0.0
    calls = 0

    async def stream(self, messages, **opts):  # type: ignore[override]
        self.calls += 1
        for item in self.script or [Delta(text="okay"), Delta(finish_reason="stop", usage=Usage(self.tokens_in, self.tokens_out))]:
            if self.wait:
                await asyncio.sleep(self.wait)
            if isinstance(item, Exception):
                raise item
            yield item

    async def predict(self, inputs, **opts):
        self.calls += 1
        return Prediction(output=inputs, usage=Usage(0, 0), model=self.name, cost_usd=30.0)


class Net:
    """What the token bucket was charged in the end."""

    def __init__(self, limiter: Any):
        self.tokens = 0
        take, correct = limiter.take_tokens, limiter.correct_tokens

        async def take_tokens(key, profile, estimate):
            await take(key, profile, estimate)
            self.tokens += estimate

        async def correct_tokens(key, profile, estimate, actual):
            await correct(key, profile, estimate, actual)
            self.tokens += actual - estimate

        limiter.take_tokens, limiter.correct_tokens = take_tokens, correct_tokens


class App:
    def __init__(self, h: PipelineHarness, client: TestClient):
        self.h, self.client = h, client
        self.key = h.key(client)
        self.net = Net(h.limiter)
        self.models = {n: Counting(n, h.config.models[n]) for n in ("fast", "backup", "big", "scan")}
        for n, m in self.models.items():
            h.registry.override(n, m)

    def post(self, path: str = "/chat", body: Any = None) -> httpx.Response:
        return self.client.post(path, json=body or HI, headers={"Authorization": f"Bearer {self.key}"})

    @property
    def rec(self) -> dict[str, Any]:
        self.client.portal.call(self.h.sink.flush)
        return read_events(self.h.root)[-1]

    @property
    def spend(self) -> Any:
        (spend,) = self.h.budgets._cache.values()
        return spend

    def rows(self) -> float:
        """What `epigram costs` adds up."""
        async def go():
            await self.h.store.flush_usage()
            return await self.h.store.spend(next(iter(self.h.budgets._cache)), self.spend.day)
        return self.client.portal.call(go)

    def check(self, usd: float, tokens: int | None = None) -> None:
        """The budget, the usage rows and the token bucket agree, and nothing is held any more."""
        assert self.spend.today == pytest.approx(usd) and self.rows() == pytest.approx(usd)
        assert self.spend.held == pytest.approx(0)
        if tokens is not None:
            assert self.net.tokens == tokens


@pytest.fixture
def app(tmp_path):
    opened = []

    def make(body: str = "    return ctx.model.stream(req.messages)", *, budget: float = 100000.0, deco: str = "",
             files: dict[str, str] | None = None, toml: str = "") -> App:
        body = textwrap.indent(textwrap.dedent(body).strip("\n"), "    ")
        source = ROUTE.format(body=body, deco=deco)
        routes = {"app/routes/chat.py": source, **(files or {})}
        h = PipelineHarness(write_app(tmp_path / f"proj{len(opened)}", TOML.format(budget=budget) + toml, routes))
        client = TestClient(h.app)
        client.__enter__()
        opened.append(client)
        return App(h, client)

    yield make
    for client in opened:
        client.__exit__(None, None, None)


# One call costs 5 + 2 * 1 = $7 and 6 tokens.

ONE = ["return ctx.model.stream(req.messages)", "return await ctx.model.complete(req.messages)",
       "async for d in ctx.model.stream(req.messages):\n    yield d",
       "return (await ctx.model.complete(req.messages)).text",
       "return ctx.models['fast'].stream(req.messages)"]


@pytest.mark.parametrize("body", ONE)
@pytest.mark.parametrize("stream", [True, False])
def test_one_call_is_charged_once(app, body, stream):
    a = app(body)
    r = a.post(body={**HI, "stream": stream})
    assert r.status_code == 200, r.text
    done = parse_sse(r.text)[-1][1] if stream else r.json()
    assert done["cost_usd"] == 7 and (done["usage"]["tokens_in"], done["usage"]["tokens_out"]) == (5, 1)
    a.check(7, 6)
    assert (a.rec["cost_usd"], a.rec["tokens_in"], a.rec["tokens_out"], a.rec["model"]) == (7, 5, 1, "fast")


TWO = ["await ctx.model.complete(req.messages)\nreturn ctx.model.stream(req.messages)",
       "first = await ctx.model.complete(req.messages)\nawait ctx.model.complete(req.messages)\nreturn first",
       "a, b = await asyncio.gather(ctx.model.complete(req.messages), ctx.model.complete(req.messages))\nreturn a.text",
       "async for d in ctx.model.stream(req.messages):\n    pass\nasync for d in ctx.model.stream(req.messages):\n    yield d",
       "await ctx.models['fast'].complete(req.messages)\nreturn await ctx.model.complete(req.messages)"]


@pytest.mark.parametrize("body", TWO)
def test_every_call_is_charged(app, body):
    a = app(body)
    r = a.post()
    assert r.status_code == 200, r.text
    assert r.json()["cost_usd"] == 14 and r.json()["usage"]["tokens_in"] == 10
    a.check(14, 12)
    assert a.rec["cost_usd"] == 14 and a.rec["tokens_out"] == 2


@pytest.mark.parametrize("body", ["return await ctx.models['big'].complete(req.messages)",
                                  "async for d in ctx.models['big'].stream(req.messages):\n    yield d",
                                  "return (await ctx.models['big'].complete(req.messages)).text"])
def test_an_answer_of_another_model_is_charged_once_at_its_price(app, body):
    a = app(body)
    assert a.post().json()["cost_usd"] == 70
    a.check(70, 6)
    assert (a.rec["model"], a.rec["cost_usd"]) == ("big", 70)


def test_a_second_call_needs_room_in_the_budget(app):
    a = app("await ctx.model.complete(req.messages)\nreturn await ctx.model.complete(req.messages)", budget=28.5)
    r = a.post()  # $22 held; then 7 spent and 22 more do not fit
    assert (r.status_code, r.json()["error"]["code"]) == (402, "budget_exceeded")
    assert a.models["fast"].calls == 1
    a.check(7, 6)


def test_calls_at_the_same_time_need_room_for_all(app):
    a = app("return (await asyncio.gather(*(ctx.model.complete(req.messages) for _ in range(3))))[0]", budget=50)
    a.models["fast"].wait = 0.02
    assert a.post().status_code == 402  # 3 * 22 do not fit
    _wait(a, 2)  # gather does not stop the other two
    assert a.models["fast"].calls == 2
    a.check(14, 12)


@pytest.mark.parametrize("call", ["ctx.model.complete(req.messages, system={s!r})", "ctx.models['fast'].complete(req.messages, system={s!r})",
                                  "ctx.model.complete([Message(role='system', content={s!r}), *req.messages])"])
def test_the_system_text_is_reserved(app, call):
    a = app(f"return await {call.format(s=LONG)}", budget=60)  # $22 fits, about $122 does not
    assert a.post().status_code == 402
    assert a.models["fast"].calls == 0
    a.check(0, 0)


def test_the_system_text_does_not_count_against_the_input_caps(app):
    a = app(f"await ctx.models['fast'].complete(req.messages, system={LONG!r})\nreturn await ctx.model.complete(req.messages, system={LONG!r})",
            toml="\n[policy]\nmax_input_tokens = 50\n")
    assert a.post().status_code == 200


def test_untrusted_text_and_its_instruction_are_reserved(app):
    a = app("docs = await ctx.untrusted(['a'], source='kb')\nreturn await ctx.model.complete([docs, *req.messages])", budget=45)
    assert a.post().status_code == 402 and a.models["fast"].calls == 0


def test_schema_instructions_are_reserved(app):
    a = app("return await ctx.model.complete(req.messages)", deco="@guard.output(schema=Answer)", budget=45)
    assert a.post().status_code == 402 and a.models["fast"].calls == 0


def test_a_larger_max_tokens_in_the_handler_is_reserved(app):
    a = app("return await ctx.model.complete(req.messages, max_tokens=100)", budget=100)
    assert a.post().status_code == 402 and a.models["fast"].calls == 0


def test_a_returned_stream_of_a_pricier_model_is_reserved_at_its_price(app):
    a = app("return ctx.models['big'].stream(req.messages)", budget=100)  # $22 fits, $220 does not
    assert a.post().status_code == 402 and a.models["big"].calls == 0


def test_a_cancelled_call_is_charged_with_the_answer(app):
    a = app("""
        try:
            async with asyncio.timeout(0.05):
                await ctx.models["big"].complete(req.messages)
        except TimeoutError:
            pass
        try:
            async with asyncio.timeout(0.05):
                await ctx.model.complete(req.messages)
        except TimeoutError:
            pass
        return "sorry"
    """)
    for m in ("fast", "big"):
        a.models[m].stream = _then_hang.__get__(a.models[m])
    assert a.post().status_code == 200
    a.check(66, 8)  # each: 2 in, 2 out; 6 * $1 + 6 * $10
    assert a.rec["cost_usd"] == 66


async def _then_hang(self, messages, **opts):
    yield Delta(text="okayokay")
    await asyncio.sleep(30)


@pytest.mark.parametrize("call", ["ctx.model.complete(req.messages)", "ctx.models['fast'].complete(req.messages)"])
def test_a_call_that_fails_after_output_is_charged(app, call):
    a = app(f"return await {call}")
    a.models["fast"].script = [Delta(text="okayokay"), UpstreamError("cut", retryable=False, before_first_token=False)]
    assert a.post().status_code >= 500
    a.check(6, 4)
    a.models["fast"].script[1] = UpstreamError("cut", retryable=True, before_first_token=False)
    assert a.post().status_code == 200  # the fallback answers: the provider bills both
    a.check(6 + 6 + 7, 4 + 4 + 6)
    assert a.rec["cost_usd"] == 13 and a.rec["model"] == "backup"


def test_a_call_that_fails_before_output_is_free(app):
    a = app("try:\n    await ctx.model.complete(req.messages)\nexcept Exception:\n    return 'sorry'")
    a.models["fast"].script = a.models["backup"].script = [UpstreamError("down", retryable=True)]
    assert a.post().json()["cost_usd"] == 0
    a.check(0, 0)


@pytest.mark.parametrize("call", ["ctx.model", "ctx.models['fast']"])
def test_usage_that_is_not_reported_is_estimated(app, call):
    a = app(f"await {call}.complete(req.messages)\nreturn await {call}.complete(req.messages)")
    a.models["fast"].script = [Delta(text="okayokay"), Delta(finish_reason="stop")]
    a.post()
    a.check(12, 8)


def test_streams_not_read_read_twice_and_left_open(app):
    a = app("ctx.model.stream(req.messages)\nctx.models['fast'].stream(req.messages)\nreturn 'hi'")
    a.post()
    assert a.models["fast"].calls == 0 and a.spend.held == 0
    a = app("s = ctx.model.stream(req.messages)\nasync for d in s:\n    pass\nasync for d in s:\n    pass\nreturn 'hi'")
    a.post()
    assert a.models["fast"].calls == 1
    a.check(7, 6)
    a = app("s = ctx.model.stream(req.messages)\nKEPT.append(s)\nawait s.__anext__()\nreturn 'hi'")
    a.post()
    a.check(4, 3)  # 2 in, and "okay"
    assert a.rec["cost_usd"] == 4


@pytest.mark.parametrize("call", ["ctx.model", "ctx.models['fast']"])
def test_a_call_after_the_response_is_reserved_and_charged(app, call):
    body = f"""
        async def later():
            await asyncio.sleep(0.05)
            await {call}.complete(req.messages)
        KEPT.append(asyncio.create_task(later()))
        return await ctx.model.complete(req.messages)
    """
    a = app(body)
    a.post()
    _wait(a, 2)
    a.check(14, 12)
    a = app(body, budget=28)
    a.post()
    time.sleep(0.15)
    assert a.models["fast"].calls == 1
    a.check(7, 6)


def test_a_call_still_running_at_the_response_is_charged(app):
    a = app("""
        KEPT.append(asyncio.create_task(ctx.model.complete(req.messages)))
        await asyncio.sleep(0)
        return "hi"
    """)
    a.models["fast"].wait = 0.05
    a.post()
    _wait(a, 1)
    a.check(7, 6)


def _wait(a: App, calls: int) -> None:
    end = time.time() + 3
    while time.time() < end and (a.models["fast"].calls < calls or a.spend.held > 0):
        time.sleep(0.01)
    time.sleep(0.02)


def test_a_first_call_refused_after_the_response_leaves_no_hold(app):
    """A background task took the request's reservation, and its top-up is refused when the request is over."""
    a = app("""
        KEPT.append(asyncio.create_task(ctx.model.complete(req.messages, system="word " * 400)))
        await asyncio.sleep(0)
        return "hi"
    """, budget=60)
    reserve, asked = a.h.budgets.reserve, []

    async def slow(ident: str, profile: str, worst: float) -> float:
        asked.append(worst)
        if len(asked) == 2:
            await asyncio.sleep(0.1)
        return await reserve(ident, profile, worst)

    a.h.budgets.reserve = slow
    a.post()
    time.sleep(0.25)
    assert len(asked) == 2 and a.models["fast"].calls == 0
    a.check(0, 0)


def test_embed_and_predict_calls_are_each_reserved_and_charged(app):
    embed = """
from epigram import Context, EmbedRequest, embed


@embed(model="fast")
async def post(req: EmbedRequest, ctx: Context):
    await ctx.model.embed(["x" * 400])
    return await ctx.model.embed(req.input)
"""
    predict = """
from pydantic import BaseModel
from epigram import Context, predict


class Doc(BaseModel):
    text: str


@predict("scan", input=Doc, output=Doc)
async def post(req: Doc, ctx: Context) -> Doc:
    await ctx.model.predict(req.model_dump())
    return Doc(**(await ctx.model.predict(req.model_dump())).output)
"""
    a = app(files={"app/routes/embed.py": embed, "app/routes/scan.py": predict}, budget=165)
    assert a.post("/embed", {"input": ["x" * 40]}).status_code == 200
    a.check(110, 110)
    r = a.post("/scan", {"text": "x"})  # 110 + 30, then 30 more do not fit
    assert r.status_code == 402 and a.models["scan"].calls == 1
    a.check(140)


def test_schema_retries_are_in_the_record(app):
    a = app("return await ctx.model.complete(req.messages)", deco='@guard.output(schema=Answer, on_fail="retry:1")')
    r = a.post()
    assert r.status_code == 422
    a.check(14, 12)
    assert a.rec["cost_usd"] == 14


@pytest.mark.anyio
async def test_parallel_requests_with_two_long_calls_stay_in_the_budget(tmp_path):
    """Each handler makes two calls with a long system text. The model bills 5% more input than the estimate."""
    body = textwrap.indent(f"await ctx.model.complete(req.messages, system={LONG!r})\n"
                           f"return await ctx.models['fast'].complete(req.messages, system={LONG!r})", "    ")
    budget = 4000.0  # a request holds 22 at first, a call about 101 + 20
    h = PipelineHarness(write_app(tmp_path / "proj", TOML.format(budget=budget),
                                  {"app/routes/chat.py": ROUTE.format(body=body, deco="")}))

    class Billed(Counting):
        async def stream(self, messages, **opts):  # type: ignore[override]
            self.calls += 1
            await asyncio.sleep(0.002 * (1 + self.calls % 7))
            sent = self.estimate_tokens([*messages]) + len(opts["system"]) // 4
            yield Delta(text="x" * 40, finish_reason="stop", usage=Usage(round(sent * 1.05), 10))

    async with h.lifespan():
        raw, _ = await create_key(h.store, "acme")
        model = Billed("fast", h.config.models["fast"])
        h.registry.override("fast", model)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(h.app), base_url="http://test") as client:
            async def ask(n: int) -> list[httpx.Response]:
                auth = {"Authorization": f"Bearer {raw}"}
                return await asyncio.gather(*(client.post("/chat", json=HI, headers=auth) for _ in range(n)))

            rs = [r for n in (20, 60, 8, 8) for r in await ask(n)]
        (spend,) = h.budgets._cache.values()
        assert {r.status_code for r in rs} == {200, 402}
        assert spend.held == pytest.approx(0)
        assert spend.today == pytest.approx(model.calls * (round(102 * 1.05) + 20), rel=0.02)
        assert 0.5 * budget < spend.today <= budget * 1.05
