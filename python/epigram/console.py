"""The session behind `epigram console`: the user's app running in-process, and the names a console line can use.

The app is a normal `Epigram` with its lifespan run, so it holds the data directory lock like a server does (decision A20):
a console and `epigram dev` never write to one event log together.

`models[name]` (also `ctx.models[name]`) has the calls of a handler's `ctx.models[name]`, but there is no request around
a console line, so every call is its own request (`_Call`): the steps of `Pipeline.handle_ai` in the same order, with
the project's default guards, and one event record with the route `console` (no leading slash: it cannot be the path of
an app route).

`client` and `models` use one API key. In the dev profile it is the dev admin key. Otherwise it is an `api` key of the
tenant `epigram-console`: its id stays the same between sessions, so budgets add up, and its secret is replaced at every
start and only ever held in memory.
"""

from __future__ import annotations

import contextlib
import os
import sys
import types
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Self

import anyio
import httpx

from epigram.app import Epigram
from epigram.config import Config, load_config
from epigram.context import Context
from epigram.conventions.discovery import SYNTHETIC_PACKAGE, RouteSpec
from epigram.errors import HTTPError, StartupError, UpstreamError
from epigram.observe.trace import Trace
from epigram.runtime.auth import authenticate, create_key, generate_key, hash_key, key_prefix
from epigram.runtime.costs import chain_worst_usd
from epigram.runtime.guards import check_complete, new_report, strings_of
from epigram.runtime.pipeline import Pipeline, _aclose, _Meter, _Own, _Rec, map_exception, new_request_id
from epigram.runtime.policy import RoutePolicy, deadline
from epigram.runtime.request_guards import RequestGuards
from epigram.storage.sqlite import SqliteStore
from epigram.types import Chat, Completion, Delta, Message, Prediction

ROUTE = "console"  # `route` of the records and usage rows of model calls made in a console
METHOD = "CONSOLE"
CONSOLE_TENANT = "epigram-console"


# ------------------------------------------------------------------ model calls


class _Call:
    """One metered, guarded and recorded model call: `async with` admits it, and closes it with accounting and the
    event record. The error a call ends with reaches the console unchanged; only the record maps it."""

    def __init__(self, models: ConsoleModels, name: str, kind: str, inputs: Any, opts: dict[str, Any]):
        self.models, self.name, self.kind = models, name, kind
        self.inputs, self.opts = inputs, {k: v for k, v in opts.items() if v is not None}
        self.p: Pipeline = models.pipeline()
        self.rec = rec = _Rec(request_id=new_request_id(), route=ROUTE, method=METHOD)
        rec.predict = kind == "predict"
        rec.trace = Trace(max_spans=self.p.config.observe.max_spans, t0=rec.t0)
        rec.trace._begin("epigram.request", None)
        rec.trace._base = 0
        self.p.watch(rec)

    async def __aenter__(self) -> Self:
        self.deadline = deadline(self.p.config.policy, RoutePolicy(), anyio.current_time())
        try:
            await self.timed(self._admit())
        except BaseException as exc:
            await self._close(exc)
            raise
        return self

    async def __aexit__(self, _type: object, exc: BaseException | None, _tb: object) -> None:
        await self._close(exc)

    async def timed(self, aw: Any) -> Any:
        """Await `aw` under the call's deadline (`[policy] request_timeout_s`)."""
        return await self.p._timed(self.deadline, None, aw)

    async def _admit(self) -> None:
        """Same order as `Pipeline.handle_ai`: key, input caps, limits, input guards, classifier, budget."""
        p, rec, tr = self.p, self.rec, self.rec.tr
        with tr._step("epigram.auth"):
            who = rec.principal = await authenticate(p.store, f"Bearer {self.models._raw_key}", p.config.profile)
        rec.limit_id, rec.limit_profile, rec.persist_usage = who.key.id, who.key.limits_profile, True
        rec.tenant_id = who.tenant.id
        model = self.model = rec.resolved = p._pick(self.name, rec)
        model.prefix_scope = who.tenant.id
        p._instrument(model, rec)
        rec.own = model.account = _Own(p, rec, RoutePolicy())
        max_tokens = 0
        if self.kind == "chat":
            max_tokens = _Meter(p, rec, RoutePolicy()).cap(model, self.opts)
        self._read_input()
        if self.kind != "predict":
            with tr._step("epigram.policy"):
                p._check_inputs(self.messages, rec.est_in)
        with tr._step("epigram.limits"):
            await p.limiter.take_request(who.key.id, who.key.limits_profile)
            if self.kind != "predict":
                await p._take_tokens(rec, who.key.id, who.key.limits_profile, rec.est_in + max_tokens)
        plan = self.guards = p._guard_plan(self.models.specs[self.kind]) if self.kind != "embed" else None
        guards = rec.guards = RequestGuards(p, rec, plan)
        checked_text: list[str] = []
        if plan is not None:
            rec.guard_plan, rec.guard = plan, {"input": None, "output": None, "policy": plan.version}
            if plan.input_active:
                body = Chat.model_construct(messages=self.messages) if self.kind == "chat" else self.inputs
                checked = await p._input_guards(rec, plan, self.kind, body, self.models.ctx)
                if checked is not body:  # masked: the model gets the masked text, and the caps hold for it too
                    self.inputs = checked.messages if self.kind == "chat" else checked
                    self._read_input()
                    if self.kind == "chat":
                        p._check_inputs(self.messages, rec.est_in)
            if plan.guards.input.moderation:
                checked_text = strings_of(self.inputs, []) if self.kind == "predict" else [m.content for m in self.messages]
            if plan.in_blocks and checked_text:
                await p._moderate_input(rec, guards, checked_text)
        with tr._step("epigram.budget"):
            cfgs = [p.config.models[n] for n in model.names]
            if self.kind == "chat":
                worst = chain_worst_usd(cfgs, rec.est_in, self.opts.get("max_tokens"), p.config.policy.max_output_tokens)
            else:
                worst = chain_worst_usd(cfgs, rec.est_in, 0, 0)
            await p._hold(rec, worst, p._moderation_worst(plan, max_tokens or p.config.policy.max_output_tokens))
        rec.invoked = True
        if checked_text:
            guards.watch_input(checked_text)
        session = self.models.ctx._guards if self.models.ctx is not None else None
        if session is not None and session.active and self.kind == "chat":  # ctx.untrusted was used in this console
            self.messages, self.opts = session.outgoing(self.messages, self.opts)

    async def checked(self, text: str) -> str:
        """A complete answer through the output guards, as on a buffered route."""
        rec, plan = self.rec, self.guards
        if plan is None or not (plan.output_stream or plan.out_blocks):
            return text
        assert rec.guard is not None and rec.guards is not None
        report = rec.guard["output"] = new_report("output")
        text = check_complete(plan.guards.output, plan.out_kinds, text, report, ROUTE)
        if plan.out_blocks:
            await self.timed(rec.guards.output([text]))
        return text

    def _read_input(self) -> None:
        rec = self.rec
        self.messages: list[Message] = []
        if self.kind == "predict":
            rec.input_value = self.inputs
            return
        if self.kind == "chat":
            self.messages = list(self.inputs)
            rec.input_text = self.messages
        else:
            self.messages = [Message(role="user", content=t) for t in self.inputs]
            rec.input_text = list(self.inputs)
        rec.est_in, rec.sent = self.model.estimate_tokens(self.messages), self.messages

    async def _close(self, exc: BaseException | None) -> None:
        rec = self.rec
        if exc is None:
            pass
        elif isinstance(exc, HTTPError):
            rec.fail(exc)
        elif isinstance(exc, (UpstreamError, StartupError)):
            rec.fail(map_exception(exc, ROUTE))
        elif isinstance(exc, Exception):  # not through map_exception: the console shows the traceback itself
            rec.fail(HTTPError(500, "internal", "internal error"))
        else:  # cancelled (Ctrl-C), or a stream the user stopped reading
            rec.cancelled, rec.status = True, 499
        await self.p._finish(types.SimpleNamespace(state=types.SimpleNamespace()), rec)  # type: ignore[arg-type]


class ConsoleModel:
    """`models[name]`: the calls of a handler's `ctx.models[name]`."""

    def __init__(self, models: ConsoleModels, name: str):
        self._models, self._name = models, name

    def __repr__(self) -> str:
        cfg = self._models.pipeline().config.models[self._name]
        chain = f", fallback {', '.join(cfg.fallback)}" if cfg.fallback else ""
        return f"<model {self._name!r}: provider {cfg.provider}{chain}; stream, complete, embed, predict>"

    @property
    def names(self) -> list[str]:
        """The model and its fallback chain."""
        return self._models.pipeline().registry.get(self._name).names

    async def complete(self, messages: list[Message], **opts: Any) -> Completion:
        async with _Call(self._models, self._name, "chat", messages, opts) as call:
            rec = call.rec
            comp = await call.timed(call.model.complete(call.messages, **call.opts))
            rec.finish_reason, text = comp.finish_reason, comp.text
            text = await call.checked(text)
            rec.out_parts = [text] if text else []
            return comp if text == comp.text else replace(comp, text=text)

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:
        async with _Call(self._models, self._name, "chat", messages, opts) as call:
            if call.guards is not None and call.guards.buffered:  # moderation that blocks needs the whole answer
                comp = await call.timed(call.model.complete(call.messages, **call.opts))
                call.rec.finish_reason = comp.finish_reason
                text = await call.checked(comp.text)
                call.rec.out_parts = [text] if text else []
                yield Delta(text=text, finish_reason=comp.finish_reason, usage=comp.usage)
                return
            guard = call.rec.og = call.guards.stream() if call.guards is not None else None
            last: Delta | None = None  # held back: text the guard still holds comes before the finish
            upstream = call.model.stream(call.messages, **call.opts)
            try:
                while True:
                    try:
                        d = await call.timed(upstream.__anext__())
                    except StopAsyncIteration:
                        break
                    if guard is not None and d.text:
                        d = replace(d, text=guard.feed(d.text))
                    call.p._absorb(call.rec, d)
                    if d.finish_reason is not None:
                        last = d
                    elif d.text or d.usage is not None:
                        yield d
                tail = guard.finish() if guard is not None else ""
                if tail:
                    end = Delta(text=tail)
                    call.p._absorb(call.rec, end)
                    yield end
                if last is not None:
                    yield last
            finally:
                await _aclose(upstream)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        async with _Call(self._models, self._name, "embed", texts, {}) as call:
            return await call.timed(call.model.embed(call.inputs))

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        async with _Call(self._models, self._name, "predict", inputs, opts) as call:
            rec = call.rec
            pred = await call.timed(call.model.predict(call.inputs, **call.opts))
            output = pred.output
            if call.guards is not None:
                output = await call.p._predict_output_guards(rec, call.guards, output, call.models.ctx)
            rec.output_value = output
            return pred if output is pred.output else replace(pred, output=output)


class ConsoleModels(Mapping[str, ConsoleModel]):
    """`models`: one `ConsoleModel` per model in epigram.toml."""

    def __init__(self, app: Epigram, raw_key: str):
        self._app, self._raw_key = app, raw_key
        self.ctx: Context | None = None  # what custom code gets; set by `Session` (the two refer to each other)

        async def post() -> None: ...

        # Guard plans are resolved per route. These two carry no decorators, so they get the [guard] defaults.
        self.specs = {k: RouteSpec(ROUTE, "post", post, Path("<console>"), k, {}) for k in ("chat", "predict")}  # type: ignore[arg-type]

    def pipeline(self) -> Pipeline:
        if self._app.pipeline is None:
            raise StartupError("this model belongs to an app that is no longer running; use models[name] again")
        return self._app.pipeline

    def __getitem__(self, name: str) -> ConsoleModel:
        if name not in self._app.config.models:
            raise KeyError(f"no model {name!r}; models: {', '.join(sorted(self)) or 'none'}")
        return ConsoleModel(self, name)

    def __iter__(self) -> Iterator[str]:
        return iter(self._app.config.models)

    def __len__(self) -> int:
        return len(self._app.config.models)

    def __repr__(self) -> str:
        return f"<models: {', '.join(self) or 'none'}>"


# ------------------------------------------------------------------ session


class Services(dict):
    """`services`: class name to the app's running singleton (a chosen adapter is one too)."""

    def __init__(self, app: Epigram):
        live = app.container._singletons
        names = [c.__name__ for c in live]
        super().__init__(
            {(c.__name__ if names.count(c.__name__) == 1 else f"{c.__module__}.{c.__name__}"): s for c, s in live.items()}
        )
        self._per_request = sorted(c.__name__ for c in app.container._registry if c not in live)

    def __missing__(self, name: str) -> Any:
        if name in self._per_request:
            raise KeyError(f"{name} is created for each request, so there is no running one; call its route with client")
        raise KeyError(f"no service {name!r}; services: {', '.join(sorted(self)) or 'none'}")


class Reload:
    """What `reload()` returns. `await` it to reload now; otherwise the console reloads when the line has finished."""

    def __init__(self, session: Session):
        self._session = session

    def __await__(self) -> Any:
        self._session.pending_reload = False
        return self._session.do_reload().__await__()


async def _console_key(store: SqliteStore) -> str:
    """A new secret for the `epigram-console` tenant's key, which is created on first use. The key id is kept, because
    budgets count per key id."""
    tenant = await store.ensure_tenant(CONSOLE_TENANT)
    live = [k for k in await store.list_keys(tenant.id) if k.revoked_at is None]
    if not live:
        return (await create_key(store, CONSOLE_TENANT, scope="api"))[0]
    raw, key_id = generate_key(), live[-1].id

    def op(conn: Any) -> None:
        store._tx(conn, lambda: conn.execute("UPDATE api_keys SET key_hash = ?, prefix = ? WHERE id = ?",
                                             (hash_key(raw), key_prefix(raw), key_id)))

    await store.run(op)
    store._forget_key(key_id)
    return raw


def _is_app_module(name: Any) -> bool:
    return isinstance(name, str) and name.split(".")[0] in ("app", SYNTHETIC_PACKAGE)


def _app_modules() -> dict[str, Any]:
    return {n: m for n, m in sys.modules.items() if _is_app_module(n)}


class Session:
    """The running app and the console's names. All methods run on the console's event loop."""

    def __init__(self, config: Config, namespace: dict[str, Any], say: Any):
        self.config, self.root, self.profile = config, Path(config.root), config.profile
        self.namespace = namespace
        self.say = say      # notes to the user, never the result of their code
        self.app: Epigram   | None = None
        self.client: httpx.AsyncClient | None = None
        self.raw_key = ""
        self.new_dev_key: Path | None = None  # the dev key file, when this session created it
        self.pending_reload = False
        self.stopping = False  # Ctrl-C must not cut the app's shutdown in half
        self._ours: dict[str, Any] = {}  # the names as we set them: a name the user reassigned is theirs
        self._mtimes: dict[Path, float] = {}

    async def start(self) -> None:
        app = Epigram(self.root, config=self.config)
        app.asgi()
        await self._run(app)

    async def _run(self, app: Epigram) -> None:
        """Start `app` and point the names at it."""
        from epigram.storage import DEV_KEY_FILE, data_dir

        app.print_dev_key = False
        key_file = data_dir(app.config) / DEV_KEY_FILE
        had_key = key_file.exists()
        await app.startup()
        try:
            assert app.store is not None and app._data_lock is not None
            with contextlib.suppress(OSError):  # best effort: a refused `epigram dev` then names the console
                app._data_lock.path.write_text(f"console pid={os.getpid()}\n", encoding="ascii")
            if not had_key and app.dev_key:
                self.new_dev_key = key_file
            self.raw_key = app.dev_key or await _console_key(app.store)
            who = await authenticate(app.store, f"Bearer {self.raw_key}", app.config.profile)
            models = ConsoleModels(app, self.raw_key)
            ctx = models.ctx = Context(new_request_id(), who.key, who.tenant, app.config, models, prompts=app.prompts,
                                       guards=self._guards(app, who))
            client = httpx.AsyncClient(  # the host is loopback, which the dev-only routes require
                transport=httpx.ASGITransport(app=app.asgi()), base_url="http://localhost",
                headers={"Authorization": f"Bearer {self.raw_key}"},
            )
        except BaseException:
            await app.shutdown()
            raise
        self.app, self.config, self.client = app, app.config, client
        self._mtimes = self._outside_files()
        self._bind({"app": app, "config": app.config, "models": models, "services": Services(app),
                    "prompts": app.prompts, "client": client, "ctx": ctx, "reload": self.reload, "Message": Message})

    @staticmethod
    def _guards(app: Epigram, who: Any) -> RequestGuards:
        """What `ctx.untrusted` needs in a console: its classifier calls count on the console's key."""
        rec = _Rec(request_id=new_request_id(), route=ROUTE, method=METHOD, principal=who, limit_id=who.key.id,
                   limit_profile=who.key.limits_profile, persist_usage=True, tenant_id=who.tenant.id)
        return RequestGuards(app.pipeline, rec, inline=True)

    def _bind(self, names: dict[str, Any]) -> None:
        for name, value in names.items():
            if name not in self.namespace or self.namespace[name] is self._ours.get(name):
                self.namespace[name] = self._ours[name] = value

    async def stop(self) -> None:
        client, self.client = self.client, None
        app, self.app = self.app, None
        self.stopping = True
        try:
            if client is not None:
                await client.aclose()
            if app is not None:
                await app.shutdown()
        finally:
            self.stopping = False

    # -- reload ------------------------------------------------------------------------------------------------------
    def reload(self) -> Reload:
        """Load code under app/ and epigram.toml again. Your variables stay."""
        self.pending_reload = True
        return Reload(self)

    async def do_reload(self) -> None:
        """Build the new app first, and stop the running one only when that worked. Raises what went wrong."""
        kept = "Nothing was reloaded: the app from before the change is still running."
        modules = _app_modules()

        def restore_modules() -> None:
            for name in _app_modules():
                del sys.modules[name]
            sys.modules.update(modules)

        try:
            app = Epigram(self.root, config=load_config(self.root, self.profile))
            app.asgi()
        except BaseException:
            restore_modules()
            self.say(kept)
            raise
        old, outside = self.app, self._mtimes
        await self.stop()
        try:
            await self._run(app)
        except BaseException:
            restore_modules()
            if old is not None:
                try:
                    await self._run(old)
                except Exception as exc:  # noqa: BLE001 (the first error is the one to raise)
                    self.say("The new app did not start, and the one from before the change did not start again "
                             f"({type(exc).__name__}). No app is running: fix the problem, then call reload() again.")
                else:
                    self.say(kept)
            raise
        self.say("Reloaded app/ and epigram.toml.")
        stale = sorted(n for n, v in self.namespace.items() if n not in self._ours and self._is_old(v))
        if stale:
            self.say(f"These variables keep the old code: {', '.join(stale)}. Import or create them again.")
        changed = sorted(str(f.relative_to(self.root)) for f, t in self._outside_files().items() if outside.get(f, t) != t)
        if changed:
            self.say(f"Changed but not reloaded, because only app/ is: {', '.join(changed)}. Restart the console.")
            self._mtimes.update({f: outside[f] for f in outside if f in self._mtimes})  # say so again next time

    @staticmethod
    def _is_old(value: Any) -> bool:
        if isinstance(value, types.ModuleType):
            return _is_app_module(value.__name__)
        return _is_app_module(getattr(value, "__module__", None)) or _is_app_module(type(value).__module__)

    def _outside_files(self) -> dict[Path, float]:
        """Loaded project modules outside app/ (a helper package next to it), with their modification times."""
        out: dict[Path, float] = {}
        for name, module in list(sys.modules.items()):
            file = getattr(module, "__file__", None)
            if not isinstance(file, str) or _is_app_module(name):
                continue
            path = Path(file)
            if path.is_relative_to(self.root) and "site-packages" not in path.parts:
                with contextlib.suppress(OSError):
                    out[path] = path.stat().st_mtime
        return out

