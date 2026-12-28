"""The agent loop with a scripted model and a real run store."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from epigram.errors import UpstreamError
from epigram.models.toolcalls import AssistantTurn, ToolCall, ToolDelta, ToolResults
from epigram.observe.trace import Trace
from epigram.runtime.agent_loop import AgentLoop, RunDelta, dump_history, load_history
from epigram.runtime.auth import create_key
from epigram.storage.runs_sqlite import SqliteRunStore
from epigram.storage.sqlite import SqliteStore
from epigram.types import Delta, Message, Usage


class Tool:
    def __init__(self, name, fn, writes=False, timeout_s=5.0):
        self.name, self.fn, self.writes, self.timeout_s, self.ran = name, fn, writes, timeout_s, 0

    def validate(self, arguments):
        if arguments == "bad":
            raise ValueError("order_id: missing")
        return {}

    async def call(self, ctx, args):
        self.ran += 1
        return await self.fn()


def says(text):
    async def fn():
        return text

    return fn


def ask_for(*calls, text=""):
    last = ToolDelta(finish_reason="stop", usage=Usage(1, 1), raw=({"type": "x"},),
                     calls=tuple(ToolCall(f"m{i}", n, a) for i, (n, a) in enumerate(calls)))
    return [*([Delta(text=text)] if text else []), last]


ANSWER = [Delta(text="All "), Delta(text="done"), Delta(finish_reason="stop", usage=Usage(1, 1))]


class World:
    """A store, the tools and a model that plays `script`, one entry per turn."""

    def __init__(self, tmp_path, script, *tools, **limits):
        self.path, self.script, self.tools = tmp_path / "metadata.db", list(script), {t.name: t for t in tools}
        self.limits = {"max_steps": 8, "max_cost_usd": None} | limits
        self.seen: list[list[Message]] = []
        self.kept: list[asyncio.Task] = []
        self.stopping = False
        self.trace = Trace()

    async def open(self):
        self.db = SqliteStore(self.path)
        self.store = SqliteRunStore(self.db, stored=None)

    async def start(self):
        await self.open()
        _, key = await create_key(self.db, "acme")
        run = await self.store.create(
            tenant_id=key.tenant_id, key_id=key.id, route="/s", model="smart", options={}, tools=list(self.tools),
            history=dump_history([Message(role="user", content="hi")]), **self.limits)
        self.id = run.id
        return await self.loop()

    async def loop(self):
        async def ask(messages):
            self.seen.append(list(messages))
            turn = self.script.pop(0)
            if isinstance(turn, Exception):
                raise turn
            for d in turn:
                yield d

        async def wrap(tool, text):
            return f"<{tool}>{text}</{tool}>"

        return AgentLoop(self.store, await self.store.get(None, self.id), self.tools, SimpleNamespace(trace=self.trace), ask=ask,
                         served_by=lambda: "smart", price=lambda u: 0.01, wrap=wrap,
                         check=lambda t: t.replace("done", "DONE"), keep=self.kept.append, stopping=lambda: self.stopping)

    async def record(self):
        return await self.store.get(None, self.id)


async def drain(loop):
    out = [d async for d in loop.deltas()]
    return "".join(d.text for d in out), [d.call[1:] for d in out if isinstance(d, RunDelta)], out[-1]


def go(coro):
    return asyncio.run(coro)


def test_lookups_run_and_the_model_gets_every_result_in_one_message(tmp_path):
    async def main():
        a, b = Tool("find", says("7 shipped")), Tool("weather", says("rain"))
        w = World(tmp_path, [ask_for(("find", "{}"), ("weather", "{}"), ("nope", "{}"), ("find", "bad"), text="Looking. "),
                             ANSWER], a, b)
        text, calls, last = await drain(await w.start())
        assert text == "Looking. All done" and last.finish_reason == "stop"
        assert ("find", "done") in calls and ("weather", "done") in calls
        user, turn, results = w.seen[1]
        assert user.content == "hi" and isinstance(turn, AssistantTurn) and isinstance(results, ToolResults)
        assert (turn.content, turn.raw, turn.raw_from) == ("Looking. ", ({"type": "x"},), "smart")
        assert [(r.id, r.error) for r in results.results] == [("m0", False), ("m1", False), ("m2", True), ("m3", True)]
        assert results.results[0].content == "<find>7 shipped</find>"
        assert "nope" in results.results[2].content and "order_id: missing" in results.results[3].content
        r = await w.record()
        assert (r.state, r.answer, r.steps, round(r.cost_usd, 4)) == ("completed", "All DONE", 2, 0.02)
        await w.db.close()

    go(main())


def test_a_change_waits_and_runs_once_after_approval(tmp_path):
    async def main():
        read, refund = Tool("find", says("ok")), Tool("refund", says("refunded"), writes=True)
        w = World(tmp_path, [ask_for(("refund", "{}"), ("find", "{}")), ANSWER], read, refund)
        _, calls, _ = await drain(await w.start())
        assert refund.ran == 0 and read.ran == 1 and ("refund", "waiting") in calls
        assert (await w.record()).state == "waiting_approval" and len(w.seen) == 1
        await w.db.close()  # approval may come after a restart
        await w.open()
        assert await w.store.recover() == []
        (c, _) = await w.store.calls(w.id)
        assert await w.store.decide(None, w.id, c.id, True, status="waiting", by="studio")
        text, _, _ = await drain(await w.loop())
        assert text == "All done" and refund.ran == 1 and read.ran == 1  # the lookup is not repeated
        assert [r.content for r in w.seen[1][-1].results] == ["<refund>refunded</refund>", "<find>ok</find>"]
        await w.db.close()

    go(main())


def test_a_rejected_change_does_not_run_and_the_model_hears_why(tmp_path):
    async def main():
        refund = Tool("refund", says("refunded"), writes=True)
        w = World(tmp_path, [ask_for(("refund", "{}")), ANSWER], refund)
        await drain(await w.start())
        (c,) = await w.store.calls(w.id)
        assert await w.store.decide(None, w.id, c.id, False, status="waiting", by="studio")
        await drain(await w.loop())
        (result,) = w.seen[1][-1].results
        assert refund.ran == 0 and result.error and "rejected" in result.content
        await w.db.close()

    go(main())


def test_wrong_arguments_never_reach_a_person(tmp_path):
    async def main():
        refund = Tool("refund", says("x"), writes=True)
        w = World(tmp_path, [ask_for(("refund", "bad")), ANSWER], refund)
        await drain(await w.start())
        assert (await w.record()).state == "completed" and refund.ran == 0
        await w.db.close()

    go(main())


@pytest.mark.parametrize(("limits", "why"), [({"max_steps": 2}, "max_steps"), ({"max_cost_usd": 0.015}, "max_cost_usd")])
def test_limits_stop_the_run(tmp_path, limits, why):
    async def main():
        w = World(tmp_path, [ask_for(("find", "{}")) for _ in range(9)], Tool("find", says("x")), **limits)
        _, _, last = await drain(await w.start())
        r = await w.record()
        assert (r.state, r.reason, len(w.seen), last.finish_reason) == ("stopped", why, 2, "stop")
        await w.db.close()

    go(main())


async def slow():
    await asyncio.sleep(5)


async def broken():
    raise RuntimeError("password is hunter2")


def test_a_failing_or_slow_lookup_is_told_to_the_model_without_its_message(tmp_path):
    async def main():
        w = World(tmp_path, [ask_for(("broken", "{}"), ("slow", "{}")), ANSWER], Tool("broken", broken),
                  Tool("slow", slow, timeout_s=0.02))
        await drain(await w.start())
        a, b = w.seen[1][-1].results
        assert a.content == "The tool failed with RuntimeError." and "longer than 0.02 s" in b.content
        await w.db.close()

    go(main())


def test_a_change_that_takes_too_long_needs_a_person_and_stops_the_later_ones(tmp_path):
    async def main():
        first, second = Tool("refund", slow, writes=True, timeout_s=0.02), Tool("mail", says("sent"), writes=True)
        w = World(tmp_path, [ask_for(("refund", "{}"), ("mail", "{}")), ANSWER], first, second)
        await drain(await w.start())
        a, b = await w.store.calls(w.id)
        await w.store.decide(None, w.id, a.id, True, status="waiting", by="studio")
        await w.store.decide(None, w.id, b.id, True, status="waiting", by="studio")
        await drain(await w.loop())
        assert (await w.record()).state == "needs_review" and second.ran == 0
        assert await w.store.decide(None, w.id, a.id, False, status="unknown", by="studio")
        await drain(await w.loop())
        assert first.ran == 1 and second.ran == 1 and (await w.record()).state == "completed"
        await w.db.close()

    go(main())


@pytest.mark.parametrize("stopping", [False, True])
def test_a_client_that_hangs_up_does_not_cut_a_change(tmp_path, stopping):
    async def main():
        begun, let = asyncio.Event(), asyncio.Event()

        async def careful():
            begun.set()
            await let.wait()
            return "refunded"

        refund = Tool("refund", careful, writes=True)
        w = World(tmp_path, [ask_for(("refund", "{}")), ANSWER], refund)
        await drain(await w.start())
        (c,) = await w.store.calls(w.id)
        await w.store.decide(None, w.id, c.id, True, status="waiting", by="studio")
        task = asyncio.create_task(drain(await w.loop()))
        await begun.wait()
        w.stopping = stopping
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        let.set()
        await asyncio.gather(*w.kept)
        (c,) = await w.store.calls(w.id)
        assert (c.status, c.result) == ("done", "refunded")
        r = await w.record()
        if not stopping:
            assert (r.state, r.reason) == ("stopped", "interrupted")
        else:  # the server restarts: the run goes on, and the change is not repeated
            assert await w.store.recover() == [w.id]
            await drain(await w.loop())
            assert refund.ran == 1 and (await w.record()).state == "completed"
        await w.db.close()

    go(main())


def test_a_model_that_fails_ends_the_run(tmp_path):
    async def main():
        w = World(tmp_path, [UpstreamError("down", retryable=True)], Tool("find", says("x")))
        with pytest.raises(UpstreamError):
            await drain(await w.start())
        assert (await w.record()).state == "failed"
        await w.db.close()

    go(main())


def test_a_reader_that_stops_early_ends_the_run(tmp_path):
    async def main():
        w = World(tmp_path, [ANSWER], Tool("find", says("x")))
        it = (await w.start()).deltas()
        await anext(it)
        await it.aclose()
        assert (await w.record()).reason == "interrupted"
        await w.db.close()

    go(main())


def test_history_of_another_version_is_refused():
    with pytest.raises(ValueError, match="format 2"):
        load_history({"v": 2, "messages": []})
