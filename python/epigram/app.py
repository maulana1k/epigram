"""The Epigram application: Starlette assembly, built-in endpoints, lifecycle and drain.

    app = Epigram(".")          # or create_app() as a uvicorn factory
    app.asgi()                  # discover -> register services -> plan handlers -> routes (built once)

Startup (lifespan): open storage and event sink -> dev admin key (dev profile) -> registry startup (local models)
-> container startup (singleton services) -> user on_startup hooks.
Jobs: job files in `app/jobs/` are discovered with the routes; the `/jobs` endpoints are always mounted
(`/jobs` is reserved); the job runner starts after the pipeline and drains with the streams.
Feedback: `POST /feedback/{request_id}` is always mounted (`/feedback` is reserved); its SQLite store
runs on the metadata store's thread.

Shutdown: drain active streams and running jobs for up to `server.drain_seconds`, cancel the rest -> user on_shutdown hooks ->
container shutdown -> registry close -> event sink flush and close -> store close.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import inspect
import ipaddress
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from epigram.config import KEYLESS_PROVIDERS, Config, load_config
from epigram.conventions.di import Container
from epigram.conventions.discovery import AI_ATTR, RouteSpec, discover
from epigram.errors import HTTPError, StartupError
from epigram.models.registry import ModelRegistry, register_engine_metrics
from epigram.observe.otlp import ExportingSink, OtlpExporter, create_exporter
from epigram.runtime.auth import authenticate, create_key, hash_key, require_scope
from epigram.runtime.budgets import LocalBudgets
from epigram.runtime.limits import LocalLimiter
from epigram.runtime.metrics import CONTENT_TYPE, Metrics
from epigram.runtime.pipeline import (
    REQUEST_ID_HEADER,
    Pipeline,
    error_body,
    error_response,
    map_exception,
    new_request_id,
)
from epigram.runtime.policy import warn_opt_outs
from epigram.storage import DEV_KEY_FILE, SEGMENT_BYTES, data_dir, db_path, events_dir
from epigram.storage.eventlog import EvlogSink
from epigram.storage.sqlite import SqliteStore

if TYPE_CHECKING:
    import httpx

log = logging.getLogger("epigram.app")

BUILTIN_PATHS = ("/healthz", "/readyz", "/metrics")
OPENAPI_PATH = "/openapi.json"  # dev profile and loopback clients only; reserved in every profile
STUDIO_PREFIX = "/_epigram"  # decision N8: dev profile and loopback clients only
DEV_TENANT = "dev"
RETENTION_INTERVAL_S = 24 * 3600  # storage.log_retention_days is applied at startup and then daily
_PATH_PARAM = re.compile(r"{(\w+)(?::[^}]*)?}")

Hook = Callable[[], Awaitable[None]]


def is_builtin_path(path: str) -> bool:
    """Whether epigram serves this path itself, so that no route file may use it."""
    from epigram.feedback.http import is_reserved as is_feedback
    from epigram.jobs.http import is_reserved as is_job
    from epigram.runtime.runs_http import is_reserved as is_run

    return (
        path in (*BUILTIN_PATHS, OPENAPI_PATH, STUDIO_PREFIX)
        or path.startswith(STUDIO_PREFIX + "/")
        or is_job(path)
        or is_feedback(path)
        or is_run(path)
    )


def path_params(path: str) -> set[str]:
    return set(_PATH_PARAM.findall(path))


def is_loopback(request: Request) -> bool:
    """True when the client address is 127.0.0.1 or ::1 (the Studio guard)."""
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _RequestIdMiddleware:
    """Adds `X-Request-Id` to every HTTP response that does not already carry one (built-ins, 404s)."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        def send_with_id(message: Message) -> Awaitable[None]:
            # A plain function returning send's awaitable: no extra coroutine per SSE chunk.
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(k.lower() == b"x-request-id" for k, _ in headers):
                    headers.append((b"x-request-id", new_request_id().encode()))
                    message = {**message, "headers": headers}
            return send(message)

        await self.app(scope, receive, send_with_id)


async def _maybe_await(value: Any) -> None:
    if inspect.isawaitable(value):
        await value


class Epigram:
    def __init__(self, root: Path | str = ".", *, profile: str | None = None, config: Config | None = None):
        self.config: Config = config if config is not None else load_config(Path(root), profile)
        self.root = Path(self.config.root)
        self._startup_hooks: list[Hook] = []
        self._shutdown_hooks: list[Hook] = []
        self._extra: list[tuple[str, Callable, list[str]]] = []
        self._app: Starlette | None = None
        self.routes: list[RouteSpec] = []
        self.services: list[type] = []
        self.container = Container(self.config)
        self.metrics = Metrics()
        register_engine_metrics(self.metrics, lambda: self.registry)
        # Set while the app runs (lifespan):
        self.store: SqliteStore | None = None
        self.sink: EvlogSink | None = None
        self.registry: ModelRegistry | None = None
        self.pipeline: Pipeline | None = None
        self.http: httpx.AsyncClient | None = None
        self.dev_key: str | None = None  # dev profile only; injected into the Studio page
        self.print_dev_key = True  # `epigram console` turns this off: its output may be logged or shared
        self._freeze_gc = False  # `epigram run` and `epigram dev` turn this on: the process is epigram's own
        self.started = False
        self._retention: asyncio.Task[None] | None = None
        self.exporter: OtlpExporter | None = None
        self.recorder: Any | None = None  # epigram.observe.dev_recorder.DevRecorder while running, dev profile only
        self._data_lock: Any | None = None
        self.job_specs: dict[str, Any] = {}  # job name -> epigram.conventions.jobs.JobSpec
        self.tools: dict[str, Any] = {}  # tool name -> epigram.conventions.tools.ToolDef
        self.runs: Any | None = None  # epigram.runtime.runs.RunHost while running
        self.prompts: Any | None = None  # epigram.conventions.prompts.PromptRegistry, set by _build
        self.job_store: Any | None = None  # epigram.storage.jobs_sqlite.SqliteJobStore while running
        self.jobs: Any | None = None  # epigram.jobs.runner.JobRunner while running
        self.feedback_store: Any | None = None  # epigram.storage.feedback_sqlite.SqliteFeedbackStore while running

    # -- user hooks ------------------------------------------------------
    def on_startup(self, fn: Callable[[], Awaitable[None]]) -> Callable:
        self._startup_hooks.append(fn)
        return fn

    def on_shutdown(self, fn: Callable[[], Awaitable[None]]) -> Callable:
        self._shutdown_hooks.append(fn)
        return fn

    def add_route(self, path: str, handler: Callable, methods: list[str]) -> None:
        """Escape hatch for code-based routes; same DI rules as route files. Call before `asgi()`."""
        if self._app is not None:
            raise StartupError(f"add_route({path!r}) called after the app was built")
        self._extra.append((path, handler, [m.lower() for m in methods]))

    # -- assembly ----------------------------------------------------------
    def asgi(self) -> Starlette:
        if self._app is None:
            self._app = self._build()
        return self._app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.asgi()(scope, receive, send)

    def _extra_specs(self) -> list[RouteSpec]:
        specs = []
        for path, handler, methods in self._extra:
            meta = getattr(handler, AI_ATTR, None)
            try:
                file = Path(inspect.getsourcefile(inspect.unwrap(handler)) or "<add_route>")
            except TypeError:
                file = Path("<add_route>")
            if meta is not None and methods != ["post"]:
                raise StartupError(f"{file}: add_route({path!r}): AI route ({meta['kind']}) must use methods=['POST']")
            for method in methods:
                specs.append(
                    RouteSpec(
                        path=path,
                        method=method,
                        handler=handler,
                        file=file,
                        kind=meta["kind"] if meta else "plain",
                        options=dict(meta.get("options", {})) if meta else {},
                    )
                )
        return specs

    def _build(self) -> Starlette:
        manifest = discover(self.root)
        from epigram.conventions.jobs import discover_jobs
        from epigram.feedback.http import routes as feedback_routes
        from epigram.jobs.http import routes as job_routes

        self.job_specs = discover_jobs(self.root)
        from epigram.conventions.prompts import check_route_prompts, discover_prompts

        self.prompts = discover_prompts(self.root)  # F210
        self.services = list(manifest.services)
        for svc in self.services:
            self.container.register(svc)
        from epigram.conventions.tools import discover_tools

        self.tools = discover_tools(self.root, self.container)
        specs = [*manifest.routes, *self._extra_specs()]
        seen: dict[tuple[str, str], Path] = {}
        routes: list[BaseRoute] = [
            Route("/healthz", self._healthz, methods=["GET"]),
            Route("/readyz", self._readyz, methods=["GET"]),
            Route("/metrics", self._metrics, methods=["GET"]),
            *self._studio_routes(),
        ]
        for spec in specs:
            if is_builtin_path(spec.path):
                raise StartupError(f"{spec.file}: route {spec.path} is reserved for a built-in endpoint")
            key = (spec.path, spec.method)
            if key in seen:
                raise StartupError(f"duplicate route {spec.method.upper()} {spec.path}: {seen[key]} and {spec.file}")
            seen[key] = spec.file
            if spec.kind != "plain":
                model = spec.options.get("model")
                if model not in self.config.models:
                    defined = ", ".join(sorted(self.config.models)) or "none"
                    raise StartupError(f"{spec.file}: route uses unknown model {model!r}; defined models: {defined}")
                self._check_route_guards(spec)
            plan = self.container.plan_handler(spec.handler, path_params(spec.path), spec.file)
            routes.append(Route(spec.path, self._endpoint(spec, plan), methods=[spec.method.upper()]))
        check_route_prompts(specs, self.prompts, self.root)  # F408
        self.routes = specs
        routes.extend(job_routes(self))
        routes.extend(feedback_routes(self))
        from epigram.runtime.runs_http import routes as run_routes

        routes.extend(run_routes(self))
        routes.extend(self._openapi_routes(specs))
        return Starlette(
            routes=routes,
            lifespan=self._lifespan,
            exception_handlers={StarletteHTTPException: self._http_exception},
            middleware=[Middleware(_RequestIdMiddleware)],
        )

    def _check_route_guards(self, spec: RouteSpec) -> None:
        """Resolve the route's guards with the config: F406 (for example an `on_fail` fallback
        model that is not defined) and F212 refuse to start, as discovery does without a config."""
        from epigram.conventions.guards import GuardOptionError, route_guards
        from epigram.diagnostics import Diagnostic

        try:
            route_guards(spec, self.config, self.root)
        except GuardOptionError as exc:
            message = f"{spec.file}: route {spec.method.upper()} {spec.path}: {exc}"
            try:
                file = Path(spec.file).resolve().relative_to(Path(self.root).resolve()).as_posix()
            except (ValueError, OSError):
                file = str(spec.file)
            raise StartupError(message, diagnostic=Diagnostic.of(exc.code, str(exc), file=file)) from None

    def _endpoint(self, spec: RouteSpec, plan: Any) -> Callable[[Request], Awaitable[Response]]:
        if spec.kind == "plain":

            async def plain(request: Request) -> Response:
                return await self._require_pipeline().handle_plain(request, spec, plan)

            return plain

        async def ai(request: Request) -> Response:
            return await self._require_pipeline().handle_ai(request, spec, plan)

        return ai

    def _require_pipeline(self) -> Pipeline:
        if self.pipeline is None:
            raise StartupError("the app has not started; run it under an ASGI server with lifespan enabled")
        return self.pipeline

    def _studio_routes(self) -> list[BaseRoute]:
        """epigram Studio (decision N8): the `/_epigram` routes, dev profile only. Each route also answers 404
        unless the client is loopback (see `epigram.studio`)."""
        if self.config.profile != "dev":
            return []
        from epigram.studio import routes

        return routes(self)

    def _openapi_routes(self, specs: list[RouteSpec]) -> list[BaseRoute]:
        """`/openapi.json`: dev profile only, loopback clients only, computed once at startup."""
        if self.config.profile != "dev":
            return []
        from epigram.openapi import document_from

        try:
            document: dict[str, Any] | None = document_from(specs, self.container, self.root, self.tools)
        except Exception:  # (a schema the generator cannot describe must not stop the dev server)
            log.exception("could not build /openapi.json")
            document = None

        async def openapi(request: Request) -> Response:
            from epigram.studio import local_only

            if not local_only(request):
                return JSONResponse(error_body("not_found", "not found", new_request_id()), status_code=404)
            if document is None:
                rid = new_request_id()
                return JSONResponse(
                    error_body("internal", "could not build the OpenAPI document; see the server log", rid),
                    status_code=500,
                )
            return JSONResponse(document)

        return [Route(OPENAPI_PATH, openapi, methods=["GET"])]

    async def _http_exception(self, request: Request, exc: Exception) -> Response:
        assert isinstance(exc, StarletteHTTPException)
        rid = new_request_id()
        headers = {**(exc.headers or {}), REQUEST_ID_HEADER: rid}
        if exc.status_code == 404:
            return JSONResponse(error_body("not_found", "not found", rid), status_code=404, headers=headers)
        return Response(str(exc.detail), status_code=exc.status_code, headers=headers)

    # -- built-in endpoints ------------------------------------------------
    async def _healthz(self, request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def readiness(self) -> list[str]:
        """Reasons the app is not ready; empty when ready (also used by `epigram doctor`)."""
        if not self.started or self.store is None or self.registry is None:
            return ["starting"]
        reasons: list[str] = []
        if not await self._storage_writable():
            reasons.append(f"storage not writable: {data_dir(self.config)}")
        status = self.registry.status()
        primaries = sorted({s.options["model"] for s in self.routes if s.kind != "plain"})
        for name in primaries:
            first = self.registry.get(name).names[0]
            st = status.get(first, {"loaded": False, "error": "unknown model"})
            if not st["loaded"]:
                reasons.append(f"model {first} not loaded" + (f": {st['error']}" if st.get("error") else ""))
        return reasons

    async def _storage_writable(self) -> bool:
        probe = data_dir(self.config) / ".readyz-probe"

        def check() -> None:
            probe.write_bytes(b"ok")
            probe.unlink()

        try:
            await asyncio.to_thread(check)
            assert self.store is not None
            await self.store.spend("", datetime.now(UTC).date())  # the store thread answers
        except Exception:  # noqa: BLE001  (any failure means not ready)
            return False
        return True

    async def _readyz(self, request: Request) -> Response:
        reasons = await self.readiness()
        if reasons:
            return JSONResponse({"status": "not_ready", "reasons": reasons}, status_code=503)
        return JSONResponse({"status": "ready"})

    async def _metrics(self, request: Request) -> Response:
        rid = new_request_id()
        try:
            if self.store is None:
                raise HTTPError(503, "upstream_unavailable", "starting")
            principal = await authenticate(self.store, request.headers.get("authorization"), self.config.profile)
            require_scope(principal, "admin")
        except Exception as exc:  # noqa: BLE001  (mapped to the error contract)
            return error_response(map_exception(exc, "GET /metrics"), rid)
        return Response(self.metrics.render(), media_type=CONTENT_TYPE, headers={REQUEST_ID_HEADER: rid})

    # -- lifecycle -----------------------------------------------------------
    @asynccontextmanager
    async def _lifespan(self, app: Starlette) -> AsyncIterator[None]:
        await self.startup()
        try:
            yield
        finally:
            await self.shutdown()

    async def startup(self) -> None:
        try:
            self._data_lock = _acquire_data_lock(self.config)  # refuses (F904): another server or a purge holds it
            self._start_recorder()
            _check_keyring(self.config)
            self.store = SqliteStore(db_path(self.config))
            self.sink = EvlogSink(events_dir(self.config), SEGMENT_BYTES)
            pipeline_sink: Any = self.sink
            otlp = self.config.observe.otlp
            if otlp.endpoint:  # export is opt-in (C6): disabled costs nothing
                if otlp.include_text:
                    log.warning("warning F805: [observe.otlp] include_text sends prompt and output text to %s", "the OTLP endpoint")
                self.exporter = create_exporter(
                    otlp, on_failure=lambda: self.metrics.inc("epigram_otlp_export_failures_total")
                )
                if self.exporter is not None:
                    self.exporter.start()
                    pipeline_sink = ExportingSink(self.sink, self.exporter)
            if self.config.profile == "dev":
                await self._ensure_dev_key()
            elif any(k.dev and k.revoked_at is None for k in await self.store.list_keys()):
                log.warning("this data directory holds the admin key of `epigram dev`; the %s profile refuses it",
                            self.config.profile)
            if any(m.provider not in KEYLESS_PROVIDERS for m in self.config.models.values()):
                # Loads httpx and the certificates (about 5 MB), so an app with local models only goes without. Here and
                # not at the first request, so an install without a working httpx fails at startup.
                from epigram.models._client import model_http_client

                self.http = model_http_client()  # gated in tests (decision R5, epigram.testing)
            self.registry = ModelRegistry(self.config, self.http)
            self.registry.secrets = _open_secret_store(self.config, self.store)  # None unless a model uses tenant keys
            await self.registry.startup()
            await self.container.startup()
            await self._sync_prompts()
            self.pipeline = Pipeline(
                self.config,
                self.store,
                pipeline_sink,
                LocalLimiter(self.config),
                LocalBudgets(self.store, self.config),
                self.registry,
                self.metrics,
                prompts=self.prompts,
            )
            self.pipeline.recorder = self.recorder
            await self._start_jobs()
            self._start_feedback()
            await self._start_runs()
            for hook in self._startup_hooks:
                await _maybe_await(hook())
        except BaseException as exc:
            if self.recorder is not None:
                self.recorder.error(exc, "startup")
            await self._close_resources()
            raise
        if self.recorder is not None:
            self.recorder.learn()
        self._retention = asyncio.get_running_loop().create_task(self._retention_loop())
        self.started = True
        warn_opt_outs(self.routes, self.root)  # policy pack: one warning per unsafe_* opt-out
        self._warn_guards()
        self._warm_guards()
        if self._freeze_gc:
            # What startup built (modules, routes, rules) stays for the life of the process. Out of the collector's
            # sight it no longer makes a full collection stop the event loop for milliseconds under load.
            gc.collect()
            gc.freeze()
        log.info("started: %d routes, profile %s", len(self.routes), self.config.profile)

    def _start_recorder(self) -> None:
        """The dev recorder that feeds Studio (decision A46). Other profiles never import it."""
        if self.config.profile == "dev":
            from epigram.observe.dev_recorder import start

            self.recorder = start(self.config, self.root)

    def _recording(self, request_id: str, route: str) -> contextlib.AbstractContextManager[None]:
        """Around an endpoint of epigram itself: what it starts and logs belongs to `request_id` in the dev recorder."""
        return contextlib.nullcontext() if self.recorder is None else self.recorder.request(request_id, route)

    async def _sync_prompts(self) -> None:
        """Record prompt versions in SQLite: F211 refuses to start outside dev, warns in dev."""
        if not self.prompts:
            return
        from epigram.conventions.prompts import sync_prompts

        assert self.store is not None
        for d in await sync_prompts(self.store, self.prompts, self.config.profile):
            log.warning("%s: warning %s: %s", d.file, d.code, d.message)

    def _warn_guards(self) -> None:
        """F409 for streaming routes an output guard buffers, F808 for observe mode outside dev."""
        from epigram.conventions.guards import guard_warnings

        for d in guard_warnings(self.routes, self.root, self.config):
            where = (d.file or "") + (f":{d.line}" if d.line else "")
            log.warning("%s: warning %s: %s", where, d.code, d.message)

    def _warm_guards(self) -> None:
        """Resolve every route's guards and build the injection rules now, so no request waits for it. A rule's regex is compiled when first tried."""
        assert self.pipeline is not None
        plans = [self.pipeline._guard_plan(spec) for spec in self.routes]
        if any(p is not None and p.guards.input.injection != "off" for p in plans):
            from epigram.runtime import guard_seams

            guard_seams.scan([""])

    async def _start_jobs(self) -> None:
        """Job store and runner. Without job files the runner never leases or reads anything."""
        from epigram.jobs.runner import JobRunner, load_listener
        from epigram.storage.jobs_sqlite import SqliteJobStore

        assert self.store is not None and self.pipeline is not None
        self.job_store = SqliteJobStore(self.store)
        listener = load_listener(self.config, self.store) if self.job_specs else None
        self.jobs = JobRunner(self.config, self.job_specs, self.job_store, self.store, self.pipeline, listener=listener)
        await self.jobs.start()

    async def _start_runs(self) -> None:
        """The host of agent runs (`ctx.model.run` and `/runs`)."""
        from epigram.runtime.runs import RunHost
        from epigram.storage.runs_sqlite import SqliteRunStore

        assert self.store is not None and self.pipeline is not None
        store = SqliteRunStore(self.store, stored=self.pipeline.stored_run_text())
        self.runs = RunHost(self.config, self.tools, self.routes, store, self.store, self.pipeline)
        self.pipeline.runs = self.runs
        await self.runs.start()

    async def _stop_runs(self) -> None:
        runs, self.runs = self.runs, None
        if runs is not None:
            try:
                await runs.stop(self.config.server.drain_seconds)
            except Exception:
                log.exception("stopping agent runs failed")

    def _start_feedback(self) -> None:
        """Feedback store on the metadata store's connection; nothing to start or close."""
        from epigram.storage.feedback_sqlite import SqliteFeedbackStore

        assert self.store is not None
        self.feedback_store = SqliteFeedbackStore(self.store)

    async def _drain_jobs(self) -> None:
        runner, self.jobs = self.jobs, None
        if runner is None:
            return
        try:
            cancelled = await runner.drain(self.config.server.drain_seconds)
            if cancelled:
                log.warning("drain timeout: cancelled %d running job(s); they resume from their last checkpoint", cancelled)
        except Exception:
            log.exception("job drain failed")

    async def _retention_loop(self) -> None:
        while True:
            sink = self.sink
            if sink is not None:
                await sink.prune(self.config.storage.log_retention_days)
            await asyncio.sleep(RETENTION_INTERVAL_S)

    async def shutdown(self) -> None:
        self.started = False
        if self._freeze_gc:
            gc.unfreeze()  # the interpreter cleans up at exit as if nothing had been frozen
        retention, self._retention = self._retention, None
        if retention is not None:
            retention.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await retention
        if self.runs is not None:
            self.runs.stopping = True  # a run cut off from here on goes on after the restart

        async def drain_streams() -> None:
            if self.pipeline is None:
                return
            try:
                cancelled = await self.pipeline.drain(self.config.server.drain_seconds)
                if cancelled:
                    log.warning("drain timeout: cancelled %d active stream(s)", cancelled)
            except Exception:
                log.exception("drain failed")

        await asyncio.gather(drain_streams(), self._drain_jobs())
        await self._stop_runs()
        if self.exporter is not None:
            try:
                await self.exporter.stop(self.config.server.drain_seconds)
            except Exception:
                log.exception("trace export flush failed")
            self.exporter = None
        for hook in self._shutdown_hooks:
            try:
                await _maybe_await(hook())
            except Exception:
                log.exception("on_shutdown hook %s failed", getattr(hook, "__name__", hook))
        try:
            await self.container.shutdown()
        except Exception:
            log.exception("service shutdown failed")
        await self._close_resources()

    async def _close_resources(self) -> None:
        if self.jobs is not None:  # startup failed after the runner started: stop it before the store closes
            await self._drain_jobs()
        await self._stop_runs()  # the same
        self.jobs = None
        self.job_store = None
        self.feedback_store = None
        steps: list[tuple[str, Callable[[], Awaitable[None]] | None]] = [
            ("registry", self.registry.aclose if self.registry else None),
            ("http client", self.http.aclose if self.http else None),
            ("event sink", self.sink.close if self.sink else None),
            ("store", self.store.close if self.store else None),
        ]
        for what, close in steps:
            if close is None:
                continue
            try:
                await close()
            except Exception:
                log.exception("closing %s failed", what)
        if self.exporter is not None:
            with contextlib.suppress(Exception):
                await self.exporter.stop(0)
            self.exporter = None
        recorder, self.recorder = self.recorder, None
        if recorder is not None:
            await asyncio.to_thread(recorder.close)
        lock, self._data_lock = self._data_lock, None
        if lock is not None:
            try:
                lock.release()
            except Exception:
                log.exception("releasing the data directory lock failed")
        self.pipeline = None
        self.registry = None
        self.http = None
        self.sink = None
        self.store = None

    async def _ensure_dev_key(self) -> None:
        """Dev profile: reuse `dev-key.txt` if it still holds a live admin key; otherwise, when no admin key
        exists, create tenant `dev` with an admin key, store it with mode 0600 and print it once."""
        assert self.store is not None
        path = data_dir(self.config) / DEV_KEY_FILE
        if path.exists():
            raw = path.read_text(encoding="utf-8").strip()
            found = await self.store.find_key_by_hash(hash_key(raw)) if raw else None
            if found is not None and found[0].revoked_at is None and found[0].scope == "admin":
                if not found[0].dev:
                    await self.store.mark_dev_key(found[0].id)
                self.dev_key = raw
                return
        keys = await self.store.list_keys()
        if any(k.scope == "admin" and k.revoked_at is None for k in keys):
            return
        raw, _ = await create_key(self.store, DEV_TENANT, scope="admin", dev=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (raw + "\n").encode())
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        self.dev_key = raw
        if self.print_dev_key:
            print(f"Dev admin key: {raw}", flush=True)  # printed once, never logged


def _acquire_data_lock(config: Config) -> Any:
    """Take the exclusive data directory lock (`storage/lock.py`) before SQLite or the event log is
    opened. The event log has one writer, so a second server on the same data directory, or a running
    `epigram purge`, makes startup fail (StartupError carrying F904)."""
    from epigram.storage.lock import DataDirInUse, acquire_server

    try:
        return acquire_server(data_dir(config))
    except DataDirInUse as exc:
        raise StartupError(f"F904: {exc}", diagnostic=exc.diagnostic) from exc


def _check_keyring(config: Config) -> None:
    """Startup keyring check (`byok.MasterKeyring`): when a model uses tenant keys, the master key
    must load, else StartupError carrying F108 (or F113 when `epigram[byok]` is missing). No cost without tenant keys."""
    if not any(m.key_source != "env" for m in config.models.values()):
        return
    from epigram.byok import ByokError, MasterKeyring

    try:
        MasterKeyring.from_env(config.byok, os.environ)
    except ByokError as exc:
        raise StartupError(str(exc), diagnostic=exc.diagnostic) from exc


def _open_secret_store(config: Config, store: Any) -> Any:
    """BYOK store for the model registry (`byok.open_secret_store`); None without tenant keys."""
    if not any(m.key_source != "env" for m in config.models.values()):
        return None
    from epigram.byok import ByokError, open_secret_store

    try:
        return open_secret_store(config, store)
    except ByokError as exc:
        raise StartupError(str(exc), diagnostic=exc.diagnostic) from exc


def create_app(root: str = ".", profile: str | None = None) -> Epigram:
    """Factory for `epigram run` / `epigram dev` (uvicorn `factory=True`). `EPIGRAM_ROOT` overrides the default root."""
    if root == "." and os.environ.get("EPIGRAM_ROOT"):
        root = os.environ["EPIGRAM_ROOT"]
    return Epigram(root, profile=profile)
