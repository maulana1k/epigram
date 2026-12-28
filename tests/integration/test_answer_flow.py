"""What happens to an answer between the model and the client when something goes wrong on the way: only a complete
answer that passed its checks is cached, unchecked text stays out of the record, and `on_fail` repeats the call the
handler made. Real SQLite and real event logs; the models are scripted and the key is made up at run time.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from _harness import chat_body
from epigram.errors import UpstreamError
from epigram.guard.untrusted import INSTRUCTION
from epigram.types import Delta, Message, Prediction, Usage
from test_guard_core import App, Fast
from test_guard_redteam import FAKE_KEY

FULL = '\n[storage]\nlog_prompts = "full"\n'
SHORT = "\n[policy]\nrequest_timeout_s = 0.3\n"


async def call(app: Any, key: str, path: str, body: dict[str, Any], cancel_when: Any) -> list[dict[str, Any]]:
    """One request whose task the server cancels once `cancel_when()` is true. Returns the ASGI messages sent."""
    todo = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if todo:
            return todo.pop()
        await asyncio.sleep(3600)
        raise AssertionError

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http", "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"authorization", f"Bearer {key}".encode()), (b"content-type", b"application/json")],
        "http_version": "1.1", "scheme": "http", "server": ("test", 80), "client": ("127.0.0.1", 1),
    }  # fmt: skip
    task = asyncio.ensure_future(app(scope, receive, send))
    for _ in range(500):
        if cancel_when():
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("the request never got to the point where it is cancelled")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return sent


def cancel(app: App, when: Any, path: str = "/chat", **body: Any) -> dict[str, Any]:
    """Cancel one request; returns its event record."""
    app.client.portal.call(call, app.h.app, app.key, path, body.pop("body", None) or chat_body("hi", **body), when)
    return app.rec


def cached(app: App) -> int:
    app.settle()
    with sqlite3.connect(app.h.root / "epigram-data" / "metadata.db") as db:
        return int(db.execute("SELECT count(*) FROM cache_entries").fetchone()[0])


def seen() -> list[Any]:
    return sys.modules["app.services.seen"].SEEN


class Replies(Fast):
    """One answer per call; an answer that is an int waits that long before it says anything."""

    usage: Usage | None = Usage(tokens_in=10, tokens_out=10)

    def __init__(self, name: str, config: Any, replies: list[str | int]):
        super().__init__(name, config)
        self.replies = list(replies)

    async def predict(self, inputs, **opts):
        return Prediction(output={}, usage=Usage(0, 0), model=self.name, cost_usd=0.0)

    async def stream(self, messages, **opts):  # type: ignore[override]
        self.calls.append((list(messages), opts))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, int):
            await asyncio.sleep(reply)
        yield Delta(text=str(reply))
        yield Delta(finish_reason="stop", usage=self.usage)


class Pieces(Fast):
    """An answer that never ends; `said` counts its pieces."""

    said = 0

    async def stream(self, messages, **opts):  # type: ignore[override]
        while True:
            yield Delta(text="piece ")
            self.said += 1
            await asyncio.sleep(0.01)


def scripted(app: App, name: str, *replies: str | int) -> Replies:
    model = app.h.registry._models[name] = Replies(name, app.h.config.models[name], list(replies))
    return model


# ------------------------------------------------------------------ the cache holds only checked, complete answers

HEAD = """
import asyncio

from pydantic import BaseModel

from epigram import Chat, Context, GuardResult, Message, cache, chat, guard, predict, stream
from app.services.seen import SEEN


class Answer(BaseModel):
    answer: str


async def slow(text: str, ctx: Context) -> GuardResult:
    SEEN.append(text)
    await asyncio.sleep(30)
    return GuardResult.ok()


async def crash(text: str, ctx: Context) -> GuardResult:
    SEEN.append(text)
    raise RuntimeError("the guard has a bug")


"""
CACHED = HEAD + """
@chat(model="fast")
@cache(ttl="1h")
{deco}
async def post(req: Chat, ctx: Context) -> stream[str]:
    {body}
"""
PLAIN_ANSWER = "return ctx.model.stream(req.messages)"
SWALLOWS = """
    async def answer():
        yield "half an "
        SEEN.append(1)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            pass

    return answer()
"""
PREDICT = HEAD + """
class In(BaseModel):
    text: str


@predict(model="fast", input=In, output=Answer)
{deco}
async def post(req: In, ctx: Context) -> Answer:
    await ctx.model.predict({{}})
    return Answer(answer=req.text)
"""


def test_cancelled_custom_guard_caches_nothing(tmp_path):
    with App(tmp_path, {"chat": CACHED.format(deco='@guard.custom(slow, on="output")', body=PLAIN_ANSWER)}, FULL) as app:
        for streamed in (True, False):
            seen().clear()
            rec = cancel(app, lambda: seen(), stream=streamed)
            assert cached(app) == 0
            assert rec["cancelled"] is True and rec["status"] == 499 and rec["trace"]["spans"][0]["status"] == "error"
            assert rec["tokens_out"] == 10 and rec["cost_usd"] > 0  # the model was paid for
            assert not rec.get("output")


def test_cancelled_schema_retry_caches_nothing(tmp_path):
    deco = '@guard.output(schema=Answer, on_fail="retry:1")'
    with App(tmp_path, {"chat": CACHED.format(deco=deco, body=PLAIN_ANSWER)}) as app:
        fast = scripted(app, "fast", "not json", 30)
        rec = cancel(app, lambda: len(fast.calls) == 2, stream=False)
        assert cached(app) == 0 and rec["cancelled"] is True


@pytest.mark.parametrize("streamed", [True, False])
def test_answer_cancelled_while_it_is_collected_is_not_cached(tmp_path, streamed):
    with App(tmp_path, {"chat": CACHED.format(deco="", body=PLAIN_ANSWER)}) as app:
        model = app.h.registry._models["fast"] = Pieces("fast", app.h.config.models["fast"])
        rec = cancel(app, lambda: model.said >= 3, stream=streamed)
        assert cached(app) == 0
        assert rec["cancelled"] is True


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.parametrize("body", [PLAIN_ANSWER, "return await ctx.model.complete(req.messages)"], ids=["stream", "complete"])
def test_request_cancelled_before_the_first_token_is_not_cached(tmp_path, body, streamed):
    with App(tmp_path, {"chat": CACHED.format(deco="", body=body)}) as app:
        fast = scripted(app, "fast", 30)
        rec = cancel(app, lambda: fast.calls, stream=streamed)
        assert cached(app) == 0
        assert rec["cancelled"] is True and rec["status"] == 499


@pytest.mark.parametrize("streamed", [True, False])
def test_handler_that_swallows_the_cancellation_is_not_cached(tmp_path, streamed):
    with App(tmp_path, {"chat": CACHED.format(deco="", body=SWALLOWS)}) as app:
        cancel(app, lambda: seen(), stream=streamed)
        assert cached(app) == 0


def test_handler_that_swallows_the_timeout_is_a_timeout(tmp_path):
    with App(tmp_path, {"chat": CACHED.format(deco="", body=SWALLOWS)}, SHORT) as app:
        res = app.post(stream=False)
        assert res.status_code == 504 and res.json()["error"]["code"] == "request_timeout"
        assert cached(app) == 0


def test_cancelled_predict_guard_caches_nothing(tmp_path):
    deco = '@cache(ttl="1h")\n@guard.custom(slow, on="output")'
    with App(tmp_path, {"p": PREDICT.format(deco=deco)}, FULL) as app:
        scripted(app, "fast", "")
        rec = cancel(app, lambda: seen(), "/p", body={"text": "raw answer"})
        assert cached(app) == 0
        assert rec["cancelled"] is True and rec["status"] == 499 and rec["output"] is None


def test_checked_answers_are_still_cached(tmp_path):
    ok = '@guard.custom(fine, on="output")'
    fine = "async def fine(text: str, ctx: Context) -> GuardResult:\n    return GuardResult.ok()\n\n\n"
    routes = {
        "plain": CACHED.format(deco="", body=PLAIN_ANSWER),
        "custom": CACHED.replace("@chat", fine + "@chat").format(deco=ok, body=PLAIN_ANSWER),
        "schema": CACHED.format(deco='@guard.output(schema=Answer, on_fail="retry:1")', body=PLAIN_ANSWER),
        "p": PREDICT.replace("@predict", fine + "@predict").format(deco='@cache(ttl="1h")\n' + ok),
    }
    with App(tmp_path, routes) as app:
        good = '{"answer": "yes"}'
        scripted(app, "fast", good)
        n = 0
        for path in ("/plain", "/custom", "/schema"):
            for text, streamed in (("a", True), ("b", False)):
                assert app.post(text, path, stream=streamed).status_code == 200
                n += 1
                assert cached(app) == n, (path, streamed)
                assert app.post(text, path, stream=streamed).status_code == 200 and app.rec["cache"] == "exact"
        assert app.post(path="/p", body={"text": "x"}).status_code == 200
        assert cached(app) == n + 1


PLAIN_ROUTE = """
import asyncio

from pydantic import BaseModel

from app.services.seen import SEEN


class In(BaseModel):
    messages: list


async def post(req: In) -> dict:
    SEEN.append(1)
    await asyncio.sleep(30)
    return {}
"""


def test_cancelled_plain_route_is_not_recorded_as_a_success(tmp_path):
    with App(tmp_path, {"chat": PLAIN_ROUTE}) as app:
        rec = cancel(app, lambda: seen())
        assert rec["status"] == 499 and rec["trace"]["spans"][0]["status"] == "error"


# ------------------------------------------------------------------ unchecked text stays out of the record

UNCACHED = CACHED.replace('@cache(ttl="1h")\n', "")
CHECKS = {
    "crash": ('@guard.custom(crash, on="output")', "", 500),
    "timeout": ('@guard.custom(slow, on="output")', SHORT, 504),
    "schema": ("@guard.output(schema=Answer)", "", 422),
}


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.parametrize("why", CHECKS)
def test_failed_check_leaves_no_raw_answer_in_the_record(tmp_path, why, streamed):
    deco, toml, status = CHECKS[why]
    with App(tmp_path, {"chat": UNCACHED.format(deco=deco, body=PLAIN_ANSWER)},
             FULL + toml + "\n[guard]\nlog_flagged_text = true\n") as app:
        scripted(app, "fast", f"the key is {FAKE_KEY}")
        assert app.post(stream=streamed).status_code == status
        rec = app.rec
        assert FAKE_KEY not in json.dumps(rec) and not rec["output"]
        assert rec["tokens_out"] == 10 and rec["cost_usd"] > 0


def test_failed_check_without_reported_usage_is_still_charged(tmp_path):
    with App(tmp_path, {"chat": UNCACHED.format(deco='@guard.custom(crash, on="output")', body=PLAIN_ANSWER)}) as app:
        scripted(app, "fast", "word " * 40).usage = None
        assert app.post(stream=False).status_code == 500
        assert app.rec["tokens_out"] > 20 and app.rec["cost_usd"] > 0


@pytest.mark.parametrize(("deco", "toml", "status"), [CHECKS["crash"], CHECKS["timeout"]], ids=["crash", "timeout"])
def test_failed_predict_check_leaves_no_raw_output_in_the_record(tmp_path, deco, toml, status):
    source = PREDICT.format(deco=deco).replace("answer=req.text", 'answer="sk-" + "proj-" + "Ab1" * 16')
    with App(tmp_path, {"p": source}, FULL + toml + "\n[guard]\nlog_flagged_text = true\n") as app:
        scripted(app, "fast", "")
        assert app.post(path="/p", body={"text": "hi"}).status_code == status
        assert FAKE_KEY not in json.dumps(app.rec) and app.rec["output"] is None


# ------------------------------------------------------------------ on_fail repeats the handler's own call

RULES = 'Message(role="system", content="RULES OF THE APP")'
GOOD = '{"answer": "yes"}'


def schema_app(tmp_path: Path, body: str, on_fail: str, toml: str = "") -> App:
    deco = f'@guard.output(schema=Answer, on_fail="{on_fail}")'
    return App(tmp_path, {"chat": UNCACHED.format(deco=deco, body=body)}, toml)


def texts(messages: list[Message]) -> list[tuple[str, str]]:
    return [(m.role, m.content) for m in messages]


@pytest.mark.parametrize(("on_fail", "model"), [("retry:2", "fast"), ("fallback:backup", "backup")])
def test_on_fail_repeats_messages_and_options(tmp_path, on_fail, model):
    body = 'return ctx.model.stream(req.messages, system="APP", temperature=0.1, stop=["END"], max_tokens=77)'
    with schema_app(tmp_path, body, on_fail) as app:
        fast = scripted(app, "fast", "bad one", "bad two", GOOD)
        backup = scripted(app, "backup", GOOD)
        assert app.post("q", stream=False, temperature=0.9, max_tokens=500).json()["output"] == {"answer": "yes"}
        again = fast.calls[1:] if model == "fast" else backup.calls
        assert len(again) == (2 if model == "fast" else 1)
        for (messages, opts), bad in zip(again, ["bad one", "bad two"], strict=False):
            assert opts["system"].startswith("APP") and opts["max_tokens"] == 77
            assert opts["temperature"] == 0.1 and opts["stop"] == ["END"]
            assert opts["system"].count("JSON Schema") == 1
            assert texts(messages)[0] == ("user", "q")
            if model == "fast":  # the handler's messages, then only the latest bad answer
                assert texts(messages)[1] == ("assistant", bad) and len(messages) == 3
            else:
                assert len(messages) == 1


def test_on_fail_uses_the_request_options_when_the_handler_set_none(tmp_path):
    with schema_app(tmp_path, PLAIN_ANSWER, "retry:1") as app:
        fast = scripted(app, "fast", "bad", GOOD)
        app.post("q", stream=False, temperature=0.4, max_tokens=33)
        assert [(o["temperature"], o["max_tokens"]) for _, o in fast.calls] == [(0.4, 33)] * 2


@pytest.mark.parametrize("on_fail", ["retry:1", "fallback:backup"])
def test_on_fail_keeps_the_untrusted_block_and_its_rule(tmp_path, on_fail):
    body = f"""docs = await ctx.untrusted(["found text"], source="kb")
    return ctx.model.stream([{RULES}, docs, *req.messages])"""
    with schema_app(tmp_path, body, on_fail) as app:
        fast, backup = scripted(app, "fast", "bad", GOOD), scripted(app, "backup", GOOD)
        assert app.post("q", stream=False).status_code == 200
        (first, _), (second, opts) = fast.calls + backup.calls
        assert texts(second)[: len(first)] == texts(first)
        assert (second[0].content + str(opts.get("system"))).count(INSTRUCTION) == 1


LAST = {
    # the route model answers after a side call
    "side-first": f"""await ctx.models["backup"].complete([Message(role="user", content="SIDE")])
    return ctx.model.stream([{RULES}, *req.messages])""",
    # the stream was made first, but it runs when it is read, after the side call
    "side-between": f"""answer = ctx.model.stream([{RULES}, *req.messages])
    await ctx.models["backup"].complete([Message(role="user", content="SIDE")])
    return answer""",
    "metered-stream": f"""answer = ctx.models["fast"].stream([{RULES}, *req.messages])
    await ctx.models["backup"].complete([Message(role="user", content="SIDE")])
    return answer""",
    "complete": f"return await ctx.model.complete([{RULES}, *req.messages])",
    "metered-complete": f'return await ctx.models["fast"].complete([{RULES}, *req.messages])',
}


@pytest.mark.parametrize("body", LAST.values(), ids=LAST)
def test_on_fail_repeats_the_call_that_ran_last(tmp_path, body):
    with schema_app(tmp_path, body, "retry:1") as app:
        fast = scripted(app, "fast", "bad", GOOD)
        scripted(app, "backup", "side answer")
        assert app.post("q", stream=False).status_code == 200
        assert texts(fast.calls[1][0])[:3] == [("system", "RULES OF THE APP"), ("user", "q"), ("assistant", "bad")]


@pytest.mark.parametrize("on_fail", ["retry:2", "fallback:backup"])
def test_on_fail_makes_no_call_when_the_handler_made_none(tmp_path, on_fail):
    guard_calls = """
async def asks(text: str, ctx: Context) -> GuardResult:
    await ctx.models["backup"].complete([Message(role="user", content="IS THIS FINE")])
    return GuardResult.ok()


@chat("""
    deco = f'@guard.custom(asks, on="input")\n@guard.output(schema=Answer, on_fail="{on_fail}")'
    source = UNCACHED.replace("@chat(", guard_calls.lstrip()).format(deco=deco, body='return "not json"')
    with App(tmp_path, {"chat": source}) as app:
        res = app.post(stream=False)
        assert res.status_code == 422 and res.json()["error"]["code"] == "schema_failed"
        assert app.fast.calls == [] and app.rec["guard"]["output"]["retries"] == 0


def test_retry_of_a_long_handler_prompt_is_not_refused_by_the_input_caps(tmp_path):
    """The caps hold for what the client sent; the handler's own additions passed the first time."""
    body = 'return ctx.model.stream([Message(role="user", content="word " * 400), *req.messages])'
    with schema_app(tmp_path, body, "retry:1", "\n[policy]\nmax_input_tokens = 100\nmax_messages = 2\n") as app:
        scripted(app, "fast", "bad", GOOD)
        assert app.post("q", stream=False).status_code == 200


def test_retry_is_charged_and_held_against_the_budget(tmp_path):
    body = 'return ctx.model.stream([Message(role="user", content="word " * 400), *req.messages], max_tokens=5)'
    with schema_app(tmp_path, body, "retry:1") as app:
        fast = scripted(app, "fast", "bad", GOOD)
        held: list[float] = []
        reserve = app.h.budgets.reserve

        async def spy(ident, profile, worst):
            held.append(worst)
            return await reserve(ident, profile, worst)

        app.h.budgets.reserve = spy
        assert app.post("q", stream=False, max_tokens=5).status_code == 200
        assert len(fast.calls) == 2 and len(held) == 3  # the request, what its call needs on top, the retry
        assert held[1] > 0.4 and held[2] > 0.4  # about 500 tokens at 1000 USD per million: the prompt the handler built
        assert spent(app) == pytest.approx(app.rec["cost_usd"])
        spans = [s["attrs"] for s in app.rec["trace"]["spans"] if s["name"] == "epigram.model"]
        assert [s.get("reason") for s in spans] == [None, "schema_retry"]


def test_first_call_keeps_its_price_when_another_model_serves_the_retry(tmp_path):
    class Once(Replies):
        async def stream(self, messages, **opts):  # type: ignore[override]
            if not self.calls:
                self.calls.append((list(messages), opts))
                raise UpstreamError("busy", retryable=True)
            async for d in super().stream(messages, **opts):
                yield d

    with schema_app(tmp_path, PLAIN_ANSWER, "retry:1") as app:
        app.h.registry._models["fast"] = Once("fast", app.h.config.models["fast"], [GOOD])
        scripted(app, "backup", "bad")
        res = app.post("q", stream=False)
        assert res.status_code == 200 and app.rec["model"] == "backup"


def test_retry_on_a_canary_goes_to_the_canary_with_the_same_prompt(tmp_path):
    toml = '\n[models.main]\nprice_in_per_mtok = 1.0\nprice_out_per_mtok = 1.0\nprovider = "mock"\ncanary = "fast"\ncanary_weight = 1.0\n'
    source = UNCACHED.replace('model="fast"', 'model="main"').format(
        deco='@guard.output(schema=Answer, on_fail="retry:1")', body=f"return ctx.model.stream([{RULES}, *req.messages])"
    )
    with App(tmp_path, {"chat": source}, toml) as app:
        fast = scripted(app, "fast", "bad", GOOD)
        assert app.post("q", stream=False).status_code == 200 and app.rec["canary"] is True
        assert len(fast.calls) == 2 and texts(fast.calls[1][0])[0] == ("system", "RULES OF THE APP")


# ------------------------------------------------------------------ a call that was cut off is still charged

PAID = """
[providers.paid]
base_url = "https://example.test/v1"
protocol = "http"

[models.percall]
provider = "paid"
endpoint = "/run"
price_per_call = 0.25

[models.perunit]
provider = "paid"
endpoint = "/run"
price_per_unit = 0.1
unit = "page"
max_units_per_call = 3
"""
PRICES = {"percall": 0.25, "perunit": 0.3}
WAITS = """
import asyncio

from pydantic import BaseModel

from epigram import Chat, Context, Message, chat, embed, predict, stream
from epigram.types import Completion, Usage


class In(BaseModel):
    text: str


class Out(BaseModel):
    ok: str


"""
TIMES_OUT = """    try:
        async with asyncio.timeout(0.1):
            {call}
    except TimeoutError:
        pass
"""
CUT_PREDICT = WAITS + """
@predict(model="{model}", input=In, output=Out)
async def post(req: In, ctx: Context) -> Out:
""" + TIMES_OUT + """    return Out(ok="yes")
"""
CUT_CHAT = WAITS + """
@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
""" + TIMES_OUT + """    return Completion(text="ok", finish_reason="stop", usage=Usage(0, 1), model="fast", cost_usd=0.0)
"""


class Hangs(Fast):
    """A model that got the call and never answers."""

    async def stream(self, messages, **opts):  # type: ignore[override]
        self.calls.append((list(messages), opts))
        await asyncio.sleep(30)
        yield Delta(text="")

    async def predict(self, inputs, **opts):
        self.calls.append(([], opts))
        await asyncio.sleep(30)

    async def embed(self, texts):
        self.calls.append(([], {}))
        await asyncio.sleep(30)


def hanging(app: App, *names: str) -> Hangs:
    for name in names:
        app.h.registry._models[name] = Hangs(name, app.h.config.models[name])
    return app.h.registry._models[names[0]]  # type: ignore[return-value]


def spent(app: App) -> float:
    return sum(s.today for s in app.h.pipeline.budgets._cache.values())


@pytest.mark.parametrize("model", PRICES)
@pytest.mark.parametrize("call", ['await ctx.model.predict({})', 'await ctx.models["MODEL"].predict({})'], ids=["route", "models"])
def test_predict_call_that_timed_out_is_charged_once(tmp_path, call, model):
    source = CUT_PREDICT.replace("{call}", call.replace("MODEL", model)).replace("{model}", model)
    with App(tmp_path, {"p": source}, PAID) as app:
        hanging(app, model)
        assert app.post(path="/p", body={"text": "x"}).status_code == 200
        assert spent(app) == pytest.approx(PRICES[model])


def test_cancelled_predict_request_is_charged(tmp_path):
    source = CUT_PREDICT.replace("0.1)", "30)").replace("{call}", "await ctx.model.predict({})")
    with App(tmp_path, {"p": source.replace("{model}", "percall")}, PAID) as app:
        model = hanging(app, "percall")
        rec = cancel(app, lambda: model.calls, "/p", body={"text": "x"})
        assert spent(app) == pytest.approx(0.25) == rec["cost_usd"]


@pytest.mark.parametrize("call", [
    'await ctx.models["fast"].complete(req.messages)',
    'await ctx.models["fast"].embed(["some words"])',
    'async for _ in ctx.models["fast"].stream(req.messages): pass',
], ids=["complete", "embed", "stream"])
def test_side_call_that_timed_out_is_charged_its_input(tmp_path, call):
    with App(tmp_path, {"chat": CUT_CHAT.replace("{call}", call)}) as app:
        hanging(app, "fast")
        assert app.post("some words here", stream=False).status_code == 200
        assert 0.001 <= app.rec["cost_usd"] <= 0.02  # a few input tokens at 0.001 USD each
        assert spent(app) == pytest.approx(app.rec["cost_usd"])


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.parametrize("cached_route", [PLAIN_ANSWER, "return await ctx.model.complete(req.messages)"], ids=["stream", "complete"])
def test_request_that_timed_out_before_the_first_token_is_charged_its_input(tmp_path, cached_route, streamed):
    with App(tmp_path, {"chat": UNCACHED.format(deco="", body=cached_route)}, SHORT) as app:
        hanging(app, "fast")
        assert app.post("some words here", stream=streamed).status_code == 504
        rec = app.rec
        assert rec["tokens_in"] > 0 and rec["tokens_out"] == 0
        assert spent(app) == pytest.approx(rec["cost_usd"]) and rec["cost_usd"] > 0


def test_the_model_that_was_working_sets_the_price_of_a_cut_off_call(tmp_path):
    class Busy(Fast):
        async def stream(self, messages, **opts):  # type: ignore[override]
            raise UpstreamError("busy", retryable=True)
            yield

    toml = SHORT + '\n[models.free]\nprovider = "mock"\nprice_in_per_mtok = 0.0\nprice_out_per_mtok = 0.0\nfallback = ["fast"]\n'
    source = UNCACHED.format(deco="", body=PLAIN_ANSWER).replace('model="fast"', 'model="free"')
    with App(tmp_path, {"chat": source}, toml) as app:
        app.h.registry._models["free"] = Busy("free", app.h.config.models["free"])
        hanging(app, "fast")
        assert app.post("some words here", stream=False).status_code == 504
        assert app.rec["model"] == "fast" and app.rec["cost_usd"] > 0


def test_a_call_that_failed_is_not_charged(tmp_path):
    class Down(Fast):
        async def predict(self, inputs, **opts):
            raise UpstreamError("down", retryable=False)

    source = CUT_PREDICT.replace("{call}", "await ctx.model.predict({})").replace("{model}", "percall")
    with App(tmp_path, {"p": source}, PAID) as app:
        app.h.registry._models["percall"] = Down("percall", app.h.config.models["percall"])
        assert app.post(path="/p", body={"text": "x"}).status_code == 503
        assert spent(app) == 0
