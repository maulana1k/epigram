"""Agent runs in the server (decisions R5, A35 and A38): ``ctx.model.run``, the continuation of a run after a person
decided or the server restarted, and the end of requests for approval that nobody answered.

A run starts inside a request and streams to its client. When it waits for a person, the request ends; what follows is a
task of the server, and the app reads the answer at ``GET /runs/{id}``. That part is charged to the key that started
the run and passes the output guards of the route. It takes no tokens from the rate limit: a refusal there would drop a
run after a person approved its change. The budget holds. With ``log_prompts = "off"`` its answer is not in the database;
`RunHost.held` has it, in memory, until the server stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import time
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from epigram.context import BoundModel, Context
from epigram.models.base import check_opts, cost_usd
from epigram.runtime.agent_loop import AgentLoop, Tool, dump_history
from epigram.storage.runs_sqlite import FINAL
from epigram.types import Delta, Message

if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import Config
    from epigram.conventions.discovery import RouteSpec
    from epigram.models.registry import ResolvedModel
    from epigram.runtime.guards import GuardPlan
    from epigram.runtime.pipeline import Pipeline, _Meter, _Rec
    from epigram.runtime.request_guards import RequestGuards
    from epigram.storage.runs_sqlite import RunCall, RunRecord, SqliteRunStore
    from epigram.storage.sqlite import SqliteStore

log = logging.getLogger("epigram.runs")

EXPIRY_CHECK_S = 60.0
RESUMES_AT_ONCE = 4


class Run:
    """What ``ctx.model.run`` returns. Return it from the handler: it streams like ``ctx.model.stream``. The run is
    stored when it is first read; `id` and `state` are None before that."""

    __slots__ = ("_gen", "_loop", "_start")

    def __init__(self, start: Callable[[], Any]):
        self._start = start
        self._loop: AgentLoop | None = None
        self._gen = self._deltas()

    @property
    def id(self) -> str | None:
        return self._loop.run.id if self._loop is not None else None

    @property
    def state(self) -> str | None:
        return self._loop.state if self._loop is not None else None

    async def _deltas(self) -> AsyncGenerator[Delta]:
        self._loop = await self._start()
        async with contextlib.aclosing(self._loop.deltas()) as inner:
            async for d in inner:
                yield d

    def __aiter__(self) -> Run:
        return self

    def __anext__(self) -> Any:
        return self._gen.__anext__()

    def aclose(self) -> Any:
        return self._gen.aclose()

    async def report(self) -> dict[str, Any] | None:
        """The `run` object of a response: the state, and the calls a person has to decide on."""
        loop = self._loop
        if loop is None:
            return None
        return {"id": loop.run.id, "state": loop.state, "reason": loop.reason,
                "calls": open_calls(loop.state, await loop.store.calls(loop.run.id))}


def open_calls(state: str, calls: Sequence[RunCall]) -> list[dict[str, Any]]:
    """The calls that wait for a person, with the arguments the tool will get. None once the run is over."""
    return [] if state in FINAL else [
        {"id": c.id, "tool": c.tool, "arguments": json.loads(c.arguments), "status": c.status}
        for c in calls if c.status in ("waiting", "unknown")
    ]


class RunHost:
    def __init__(self, config: Config, tools: Mapping[str, Tool], specs: Sequence[RouteSpec], store: SqliteRunStore,
                 db: SqliteStore, pipeline: Pipeline):
        self.config, self.tools, self.store, self.db, self.pipeline = config, dict(tools), store, db, pipeline
        self.specs = {s.path: s for s in specs if s.kind in ("chat", "generate")}
        self.stopping = False
        self._changes: set[asyncio.Task[Any]] = set()  # tools that change data: never cut off while the server runs
        self._resumes: set[asyncio.Task[Any]] = set()
        self._slots = asyncio.Semaphore(RESUMES_AT_ONCE)
        self._sweeper: asyncio.Task[None] | None = None
        self._held: dict[str, tuple[float, str]] = {}  # run id -> when, answer

    # -- the answers that are not stored ---------------------------------------------------------------------------
    def _hold(self, run_id: str, answer: str) -> None:
        self._held[run_id] = (time.time(), answer)

    def held(self, run_id: str) -> str | None:
        """With ``log_prompts = "off"``: the answer of a run that ended after its request. Nobody was there to get it,
        and the database does not have it."""
        found = self._held.get(run_id)
        return None if found is None else found[1]

    def _drop_held(self, keep_days: int) -> None:
        cutoff = time.time() - keep_days * 86400
        self._held = {i: h for i, h in self._held.items() if h[0] > cutoff}

    # -- lifecycle -------------------------------------------------------------------------------------------------
    async def start(self) -> None:
        for run_id in await self.store.recover():
            log.info("run %s goes on after a restart", run_id)
            self.resume(run_id)
        self._sweeper = asyncio.create_task(self._sweep())

    async def _sweep(self) -> None:
        while True:
            try:
                if n := await self.store.expire_due():
                    log.info("%d run(s) ended: nobody decided on their calls in time", n)
                await self.store.prune_finished(self.config.storage.log_retention_days)
                self._drop_held(self.config.storage.log_retention_days)
            except Exception:
                log.exception("runs: the check for old runs failed")
            await asyncio.sleep(EXPIRY_CHECK_S)

    async def stop(self, timeout_s: float) -> None:
        """Runs that are not done stay open and go on after the restart. Tools that change data get `timeout_s` to end;
        one that is still busy then needs a person."""
        self.stopping = True
        background = [*self._resumes, *([self._sweeper] if self._sweeper is not None else [])]
        for t in background:
            t.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        if self._changes:
            _, late = await asyncio.wait(list(self._changes), timeout=max(timeout_s, 0.0))
            for t in late:
                t.cancel()
            await asyncio.gather(*late, return_exceptions=True)

    def _keep(self, task: asyncio.Task[Any]) -> None:
        self._changes.add(task)
        task.add_done_callback(self._changes.discard)

    # -- in a request ----------------------------------------------------------------------------------------------
    def for_request(self, rec: _Rec, spec: RouteSpec, resolved: ResolvedModel, plan: GuardPlan | None,
                    ctx: Context) -> Callable[..., Run]:
        """The `run` of one request's ``ctx.model``."""

        def run(bound: BoundModel, messages: Sequence[Message], tools: Sequence[str], max_steps: int,
                max_cost_usd: float | None, opts: dict[str, Any]) -> Run:
            names = self._check(tools, max_steps, max_cost_usd)
            check_opts(opts, public=True)
            if rec.principal is None:
                raise RuntimeError(f"{spec.path}: ctx.model.run needs an API key, so it cannot be used on a public route")
            if plan is not None and plan.buffered:
                raise RuntimeError(f"{spec.path}: ctx.model.run cannot be used on a route whose whole answer is checked "
                                   "before it is sent (an output schema, a custom output guard or blocking moderation)")
            merged = bound._opts(opts)
            assert rec.own is not None and rec.guards is not None
            own, guards, key = rec.own, rec.guards, rec.principal.key

            async def start() -> AgentLoop:
                record = await self.store.create(
                    tenant_id=key.tenant_id, key_id=key.id, route=spec.path, model=spec.options["model"],
                    history=dump_history(messages), options=merged, tools=names, max_steps=max_steps,
                    max_cost_usd=max_cost_usd)
                if rec.scope is not None:
                    rec.scope.started("run", record.id, spec.path)
                return self._loop(record, resolved, rec, own, plan, guards, ctx)

            return Run(start)

        return run

    def _check(self, tools: Sequence[str], max_steps: int, max_cost_usd: float | None) -> list[str]:
        if isinstance(tools, str) or not tools:
            raise ValueError("tools must be a list of tool names")
        for name in tools:
            if name not in self.tools:
                known = ", ".join(sorted(self.tools)) or "none"
                raise ValueError(f"no tool named {name!r} in app/tools/; tools: {known}")
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError(f"max_steps must be an int of at least 1; got {max_steps!r}")
        if max_cost_usd is not None and not max_cost_usd > 0:
            raise ValueError(f"max_cost_usd must be above 0; got {max_cost_usd!r}")
        return list(dict.fromkeys(tools))

    def _loop(self, record: RunRecord, resolved: ResolvedModel, rec: _Rec, account: _Meter, plan: GuardPlan | None,
              guards: RequestGuards, ctx: Context, hold: Callable[[str], None] = lambda answer: None) -> AgentLoop:
        model = self.pipeline._sibling(resolved, rec, account)
        model.tools = tuple(self.tools[n].spec for n in record.tools if n in self.tools)  # type: ignore[attr-defined]
        bound = BoundModel(model, guards=guards)
        # Tool results are data from outside. The sentence that says so is there from the first step on, as a system
        # prompt that changes on the way loses the prompt cache, and some models refuse it.
        guards.mark_used()

        def ask(messages: list[Message]) -> Any:
            return bound.stream(messages, **record.options)

        async def wrap(tool: str, text: str) -> str:
            return (await guards.untrusted(ctx, text, source=tool, mark="delimit")).content

        def check(text: str) -> str:
            from epigram.runtime.guards import flagged

            stream = plan.stream(guards.system) if plan is not None else None
            if stream is None:
                return text
            text = stream.feed(text) + stream.finish()
            if rec.scope is not None and flagged({"input": None, "output": stream.report()}):
                rec.scope.hide = not self.config.guard.log_flagged_text
            return text

        def failed(tool: str, exc: Exception) -> None:
            if rec.scope is not None:
                rec.scope.error(exc, f"tool {tool}", always=True)

        return AgentLoop(
            self.store, record, self.tools, ctx, ask=ask, served_by=lambda: model.served_by,
            price=lambda usage: cost_usd(self.config.models[model.served_by or model.names[0]], usage),
            wrap=wrap, check=check, keep=self._keep, stopping=lambda: self.stopping, hold=hold, failed=failed)

    # -- after the request -----------------------------------------------------------------------------------------
    def resume(self, run_id: str) -> None:
        """Continue a run that this process owns: `recover` or the last `decide` handed it over."""
        if self.stopping:
            return  # it is `running` in the store: the next start continues it
        task = asyncio.create_task(self._resume(run_id), name=f"epigram-run-{run_id}")
        self._resumes.add(task)
        task.add_done_callback(self._resumes.discard)

    async def _resume(self, run_id: str) -> None:
        from epigram.runtime.pipeline import map_exception

        async with self._slots:
            rec: _Rec | None = None
            try:
                opened = await self._reopen(run_id)
                if opened is None:
                    return
                loop, rec = opened
                async with contextlib.aclosing(loop.deltas()) as deltas:
                    async for d in deltas:
                        rec.finish_reason = d.finish_reason or rec.finish_reason
            except asyncio.CancelledError:
                if rec is not None:
                    rec.cancelled = True
                raise
            except Exception as exc:  # noqa: BLE001  (the run holds the reason; a message may hold private text)
                log.warning("run %s failed with %s", run_id, type(exc).__name__)
                await self.store.finish(run_id, "failed", reason="internal")  # nothing when the loop has ended it
                if rec is not None:
                    if rec.scope is not None:
                        rec.scope.error(exc, f"RUN {rec.route}")
                    rec.fail(map_exception(exc, f"RUN {rec.route}"))
            finally:
                if rec is not None:
                    self._record(rec)

    def _record(self, rec: _Rec) -> None:
        """What happened after the request is a record of its own in the event log, with the method `RUN` and the id of
        the run: the model calls, the tools and the cost."""
        rec.end, rec.accounted = time.perf_counter(), True
        try:
            self.pipeline._finalize_usage(rec)
        except Exception:
            log.exception("run %s: usage finalization failed", rec.request_id)
        self.pipeline._write_record(rec)

    async def _reopen(self, run_id: str) -> tuple[AgentLoop, _Rec] | None:
        from epigram.observe.trace import Trace
        from epigram.runtime.auth import Principal
        from epigram.runtime.pipeline import _Meter, _ModelsView, _Rec
        from epigram.runtime.policy import RoutePolicy
        from epigram.runtime.request_guards import RequestGuards
        from epigram.storage.jobs_sqlite import SqliteJobStore

        record = await self.store.get(None, run_id)
        if record is None or record.state != "running":
            return None
        found = await SqliteJobStore(self.db).key_state(record.key_id)
        if found is None or found[0].revoked_at is not None:
            await self.store.finish(run_id, "failed", reason="key_revoked")
            return None
        spec = self.specs.get(record.route)
        if spec is None or record.model not in self.config.models:
            await self.store.finish(run_id, "failed", reason="route_removed")
            return None
        key, tenant = found
        p = self.pipeline
        rec = _Rec(request_id=record.id, route=record.route, method="RUN")
        rec.trace = Trace(max_spans=self.config.observe.max_spans, t0=rec.t0)
        rec.trace._begin("epigram.request", None)
        rec.trace._base = 0
        p.watch(rec, run_id=record.id)
        rec.principal = Principal(key=key, tenant=tenant)
        rec.limit_id, rec.limit_profile, rec.persist_usage = key.id, key.limits_profile, True
        rec.tenant_id = tenant.id
        plan = p._guard_plan(spec)
        guards = rec.guards = RequestGuards(p, rec, plan, inline=True)
        meter = _Meter(p, rec, RoutePolicy(unsafe_no_limits=True))
        resolved = rec.resolved = p.registry.pick(record.model, tenant.id, key.id)
        resolved.prefix_scope = tenant.id
        ctx = Context(record.id, key, tenant, self.config, _ModelsView(p.registry, meter, None, tenant.id),
                      trace=rec.trace, prompts=p.prompts, guards=guards)
        off = self.config.storage.log_prompts == "off"
        hold = functools.partial(self._hold, run_id) if off else lambda answer: None
        return self._loop(record, resolved, rec, meter, plan, guards, ctx, hold), rec
