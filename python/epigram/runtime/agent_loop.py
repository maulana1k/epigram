"""The agent loop: ask the model, run the tools it asks for, give it the results, until it answers (decisions R5, A35
and A38). Internal; handlers use ``ctx.model.run``.

One `AgentLoop` drives one saved run, from its start or from where it stopped. The order inside a step is what makes a
run safe to continue: the model's turn and its calls are saved first, then each call is claimed in the store, then its
tool runs, then its result is saved. A turn that is cut off before it is saved is asked for again; a saved call is
never started twice.

A call that changes data waits for a person. Its tool runs in a task of its own, which goes on when the client hangs up:
cutting it off would leave a change half done. When such a tool takes too long, or the server stops in the middle,
nobody knows what happened, so the run becomes ``needs_review``.

The history only grows: some models refuse a conversation whose earlier turns were edited.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import anyio

from epigram.errors import EpigramError
from epigram.models.toolcalls import AssistantTurn, ToolCall, ToolDelta, ToolResult, ToolResults
from epigram.storage.runs_sqlite import NewCall, RunCall, RunRecord, RunState
from epigram.types import Delta, Message, Usage

if TYPE_CHECKING:  # pragma: no cover
    from epigram.storage.runs_sqlite import SqliteRunStore

log = logging.getLogger("epigram.runs")

HISTORY_VERSION = 1
READS_AT_ONCE = 8


class Tool(Protocol):
    """What the loop needs of `epigram.conventions.tools.ToolDef`."""

    name: str
    writes: bool
    timeout_s: float

    def validate(self, arguments: str) -> dict[str, Any]: ...

    async def call(self, ctx: Any, args: dict[str, Any]) -> str: ...


@dataclass(frozen=True, slots=True)
class RunDelta(Delta):
    """Progress of a tool call, for the client: its id, the tool and a status. Never arguments or results."""

    call: tuple[str, str, str] | None = None


def dump_history(messages: Sequence[Message]) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for m in messages:
        item: dict[str, Any] = {"role": m.role, "content": m.content}
        if isinstance(m, AssistantTurn):
            item["calls"] = [[c.id, c.name, c.arguments] for c in m.calls]
            if m.raw is not None:
                item |= {"raw": list(m.raw), "raw_from": m.raw_from}
        elif isinstance(m, ToolResults):
            item["results"] = [[r.id, r.content, r.error] for r in m.results]
        out.append(item)
    return {"v": HISTORY_VERSION, "messages": out}


def load_history(saved: Mapping[str, Any]) -> list[Message]:
    if saved.get("v") != HISTORY_VERSION:
        raise ValueError(f"saved run has format {saved.get('v')!r}; this version reads {HISTORY_VERSION}")
    out: list[Message] = []
    for item in saved["messages"]:
        if "calls" in item:
            raw = item.get("raw")
            out.append(AssistantTurn(content=item["content"], calls=tuple(ToolCall(*c) for c in item["calls"]),
                                     raw=None if raw is None else tuple(raw), raw_from=item.get("raw_from")))
        elif "results" in item:
            out.append(ToolResults(content=item["content"], results=tuple(ToolResult(*r) for r in item["results"])))
        else:
            out.append(Message(role=item["role"], content=item["content"]))
    return out


class AgentLoop:
    """`ask(messages)` streams one turn of the model. `served_by()` and `price(usage)` tell which model answered and what
    it cost. `wrap(tool, text)` marks a tool's result as data; `check(text)` applies the output guards to the answer that
    is kept, and `hold(answer)` gets it just before the run ends. `failed(tool, exc)` hears why a tool failed. `stopping()`
    is true while the server shuts down: the run then stays open and goes on after the restart."""

    def __init__(
        self, store: SqliteRunStore, run: RunRecord, tools: Mapping[str, Tool], ctx: Any, *,
        ask: Callable[[list[Message]], AsyncGenerator[Delta]], served_by: Callable[[], str | None],
        price: Callable[[Usage], float], wrap: Callable[[str, str], Awaitable[str]], check: Callable[[str], str],
        keep: Callable[[asyncio.Task[Any]], None], stopping: Callable[[], bool] = lambda: False,
        hold: Callable[[str], None] = lambda answer: None,
        failed: Callable[[str, Exception], None] = lambda tool, exc: None,
    ):
        self.store, self.run, self.ctx = store, run, ctx
        self.tools = {n: tools[n] for n in run.tools if n in tools}
        self.ask, self.served_by, self.price = ask, served_by, price
        self.wrap, self.check, self.keep, self.stopping, self.hold = wrap, check, keep, stopping, hold
        self.failed = failed
        self.state: RunState = run.state
        self.reason: str | None = run.reason
        self.messages: list[Message] = load_history(run.history)
        self.steps, self.cost = run.steps, run.cost_usd

    async def _finish(self, state: RunState, reason: str | None = None, answer: str | None = None) -> None:
        self.state, self.reason = state, reason
        if answer is not None:
            self.hold(answer)
        await self.store.finish(self.run.id, state, reason=reason, answer=answer, cost_usd=self.cost, steps=self.steps)

    async def deltas(self) -> AsyncIterator[Delta]:
        """Text and tool progress until the run answers, stops or waits. The last delta has a finish reason."""
        try:
            if self.messages and isinstance(self.messages[-1], AssistantTurn):  # continued inside a step
                async with contextlib.aclosing(self._calls(await self.store.calls(self.run.id, self.steps))) as progress:
                    async for d in progress:
                        yield d
            while self.state == "running":
                if (why := self._limit()) is not None:
                    await self._finish("stopped", why)
                    break
                parts: list[str] = []
                last: Delta | None = None
                async with contextlib.aclosing(self.ask(self.messages)) as answer:
                    async for d in answer:
                        if d.text:
                            parts.append(d.text)
                            yield Delta(text=d.text)
                        if d.usage is not None:
                            self.cost += self.price(d.usage)
                        if d.finish_reason is not None:
                            last = d
                text = "".join(parts)
                if not isinstance(last, ToolDelta) or not last.calls:
                    self.steps += 1
                    await self._finish("completed", None, self.check(text))
                    yield Delta(finish_reason=last.finish_reason if last is not None else "stop")
                    return
                async with contextlib.aclosing(self._calls(await self._save(text, last))) as progress:
                    async for d in progress:
                        yield d
            yield Delta(finish_reason="stop")
        except (asyncio.CancelledError, GeneratorExit):
            if self.state == "running" and not self.stopping():
                with anyio.CancelScope(shield=True):
                    await self._finish("stopped", "interrupted")
            raise
        except Exception as exc:
            if self.state == "running":
                await self._finish("failed", getattr(exc, "code", None) if isinstance(exc, EpigramError) else "internal")
            raise

    def _limit(self) -> str | None:
        if self.steps >= self.run.max_steps:
            return "max_steps"
        if self.run.max_cost_usd is not None and self.cost >= self.run.max_cost_usd:
            return "max_cost_usd"
        return None

    async def _save(self, text: str, turn: ToolDelta) -> list[RunCall]:
        """Check the calls, then save them with the turn. A call that cannot run is never shown to a person."""
        calls = []
        for c in turn.calls:
            tool, status, result = self.tools.get(c.name), "ready", None
            if tool is None:
                status, result = "failed", f"There is no tool named {c.name!r}."
            else:
                try:
                    tool.validate(c.arguments)
                    status = "waiting" if tool.writes else "ready"
                except ValueError as exc:
                    status, result = "failed", f"Wrong arguments: {exc}"
            calls.append(NewCall(c.id, c.name, tool is not None and tool.writes, c.arguments, status, result))  # type: ignore[arg-type]
        raw_from = self.served_by() if turn.raw is not None else None
        self.messages = [*self.messages, AssistantTurn(content=text, calls=turn.calls, raw=turn.raw, raw_from=raw_from)]
        self.steps += 1
        return await self.store.save_step(
            self.run.id, step=self.steps, history=dump_history(self.messages), cost_usd=self.cost, calls=calls)

    async def _calls(self, calls: list[RunCall]) -> AsyncGenerator[Delta]:
        """Run what may run: lookups side by side, then changes one after the other, in the model's order. Then either
        wait for a person or give the model all results in one message."""
        reads = [c for c in calls if c.status == "ready" and not c.writes]
        for c in reads:
            yield RunDelta(call=(c.id, c.tool, "started"))
        limit = asyncio.Semaphore(READS_AT_ONCE)

        async def one(c: RunCall) -> str:
            async with limit:
                return await self._execute(c)

        tasks = [asyncio.create_task(one(c)) for c in reads]
        try:
            for c, t in zip(reads, tasks, strict=True):
                yield RunDelta(call=(c.id, c.tool, await t))
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        unknown = False
        for c in calls:
            if c.status == "ready" and c.writes:
                yield RunDelta(call=(c.id, c.tool, "started"))
                status = await self._execute(c)
                yield RunDelta(call=(c.id, c.tool, status))
                if status == "unknown":  # the later changes may depend on this one
                    unknown = True
                    break
            elif c.status == "waiting":
                yield RunDelta(call=(c.id, c.tool, "waiting"))
        if unknown or any(c.status == "waiting" for c in calls):
            self.state = await self.store.pause(self.run.id)
            return
        results = []
        for c in await self.store.calls(self.run.id, self.steps):
            if c.result is None:
                raise RuntimeError(f"run {self.run.id}: a call of {c.tool} has no result ({c.status})")
            done = c.status == "done"
            results.append(ToolResult(c.model_id, await self.wrap(c.tool, c.result) if done else c.result, error=not done))
        self.messages = [*self.messages, ToolResults.of(results)]
        await self.store.save_history(self.run.id, dump_history(self.messages))

    async def _execute(self, call: RunCall) -> str:
        """Claim and run one call; returns its status."""
        if not await self.store.claim(call.id):
            raise RuntimeError(f"run {self.run.id}: a call of {call.tool} was started elsewhere")
        task = asyncio.create_task(self._tool(call))
        if not call.writes:
            return await task
        self.keep(task)
        return await asyncio.shield(task)

    async def _tool(self, call: RunCall) -> str:
        tool = self.tools.get(call.tool)
        status, result = "failed", None
        trace = self.ctx.trace
        span = trace._begin("epigram.tool", trace._base, {"tool": call.tool})  # no arguments: they can hold private data
        if tool is None:  # removed from the app since the run paused
            result = f"The tool {call.tool!r} is not available any more."
        else:
            timer = asyncio.timeout(tool.timeout_s)
            try:
                args = tool.validate(call.arguments)
                async with timer:
                    result = await tool.call(self.ctx, args)
                status = "done"
            except Exception as exc:  # noqa: BLE001  (the model is told; the message may hold private text)
                late = isinstance(exc, TimeoutError) and timer.expired()
                what = f"took longer than {tool.timeout_s:g} s" if late else f"failed with {type(exc).__name__}"
                log.warning("run %s: tool %s %s", self.run.id, call.tool, what)
                self.failed(call.tool, exc)
                result = f"The tool {what}."
                if tool.writes and late:
                    status, result = "unknown", None
                elif tool.writes:
                    result += " It may or may not have changed something."
        trace._end(span, None if status == "done" else "error", {"outcome": status})
        await self.store.end_call(call.id, status, result)  # type: ignore[arg-type]
        return status
