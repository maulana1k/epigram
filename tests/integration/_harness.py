"""Shared helpers for integration tests: write small apps to tmp_path, parse SSE, assemble a pipeline app.

`PipelineHarness` wires discovery, DI, real SQLite, a real event log and the Pipeline into a Starlette app without
the Epigram class, so the pipeline tests exercise the pipeline alone.
"""

from __future__ import annotations

import json
import re
import textwrap
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from epigram import _core
from epigram.config import load_config
from epigram.conventions.di import Container
from epigram.conventions.discovery import discover
from epigram.models.registry import ModelRegistry
from epigram.runtime.auth import create_key
from epigram.runtime.budgets import LocalBudgets
from epigram.runtime.limits import LocalLimiter
from epigram.runtime.metrics import Metrics
from epigram.runtime.pipeline import Pipeline
from epigram.storage import events_dir
from epigram.storage.eventlog import EvlogSink
from epigram.storage.sqlite import SqliteStore
from starlette.applications import Starlette
from starlette.routing import Route

BASE_TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0
fallback = ["backup"]

[models.backup]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0

[limits.default]
requests_per_min = 1000
tokens_per_min = 1000000
budget_usd_per_day = 100.0
budget_usd_per_month = 1000.0
"""

CHAT_ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


def write_app(root: Path, toml: str, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "epigram.toml").write_text(textwrap.dedent(toml), encoding="utf-8")
    for d in ("app", "app/routes", "app/services"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "__init__.py").touch()
    for rel, src in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(src), encoding="utf-8")
    return root


def studio_js(client: Any) -> str:
    """Every script file of Studio, as the server sends it, as one text."""
    from epigram.studio import scripts

    out = []
    for name in scripts():
        r = client.get(f"/_epigram/{name}")
        assert r.status_code == 200, name
        out.append(r.text)
    return "\n".join(out)


def parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event, data = None, None
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        events.append((event, data))
    return events


def read_events(root: Path, config: Any = None) -> list[dict[str, Any]]:
    d = events_dir(config) if config is not None else root / "epigram-data" / "events"
    if not d.exists():
        return []
    return [json.loads(r[1]) for r in _core.EventLogReader.open(str(d))]


def chat_body(text: str = "hi", **extra: Any) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": text}], **extra}


class PipelineHarness:
    def __init__(self, root: Path, profile: str = "test"):
        self.root = root
        self.config = load_config(root, profile, env={})
        manifest = discover(root)
        self.container = Container(self.config)
        for svc in manifest.services:
            self.container.register(svc)
        routes = []
        for spec in manifest.routes:
            plan = self.container.plan_handler(spec.handler, set(re.findall(r"{(\w+)}", spec.path)), spec.file)
            routes.append(Route(spec.path, endpoint=self._endpoint(spec, plan), methods=[spec.method.upper()]))
        self.app = Starlette(routes=routes, lifespan=self._lifespan)
        self.metrics = Metrics()

    def _endpoint(self, spec, plan):
        async def endpoint(request):
            if spec.kind == "plain":
                return await self.pipeline.handle_plain(request, spec, plan)
            return await self.pipeline.handle_ai(request, spec, plan)

        return endpoint

    @asynccontextmanager
    async def lifespan(self):
        async with self._lifespan(self.app):
            yield self

    @asynccontextmanager
    async def _lifespan(self, app):
        data = self.root / "epigram-data"
        self.store = SqliteStore(data / "metadata.db")
        self.sink = EvlogSink(data / "events", 1 << 20)
        self.http = httpx.AsyncClient()
        self.registry = ModelRegistry(self.config, self.http)
        await self.registry.startup()
        await self.container.startup()
        self.limiter = LocalLimiter(self.config)
        self.budgets = LocalBudgets(self.store, self.config)
        self.pipeline = Pipeline(
            self.config, self.store, self.sink, self.limiter, self.budgets, self.registry, self.metrics
        )
        try:
            yield
        finally:
            await self.pipeline.drain(0)
            await self.container.shutdown()
            await self.registry.aclose()
            await self.http.aclose()
            await self.sink.close()
            await self.store.close()

    def key(self, client, tenant: str = "acme", scope: str = "api", limits: str = "default") -> str:
        raw, _ = client.portal.call(create_key, self.store, tenant, scope, limits)
        return raw
