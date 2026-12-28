"""Test helpers for epigram apps.

Enable the fixtures with `pytest_plugins = ["epigram.testing"]` in `tests/conftest.py` (`epigram test` also loads them).
Async tests run on anyio's pytest plugin (installed with Starlette): mark them with `pytest.mark.anyio`.

    pytestmark = pytest.mark.anyio

    async def test_chat(client, mock_model):
        mock_model("fast", ["Hel", "lo"])
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}]})

Fixtures: `epigram_root` (project root, found by walking up from the test file to `epigram.toml`), `epigram_app` (started
`Epigram` with the `test` profile and a temporary data directory), `client` (httpx.AsyncClient with an admin key),
`mock_model(name, script)` (it covers the model's canary too). Outside pytest use `running_app(root)` and `make_client(app)`.

Tests cannot spend money (decision R5): while this plugin is loaded, and inside `running_app`, the app's model calls to a
hosted provider (any host that is not a loopback address) fail with F606 before a request is sent. Replace the model
with `mock_model`, or opt a test in with `@pytest.mark.allow_hosted` (outside pytest: `running_app(...,
allow_hosted=True)`).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from epigram.app import Epigram
from epigram.config import load_config
from epigram.errors import StartupError
from epigram.models._http import HOSTED_GATE, hosted_calls
from epigram.models.mock import MockModel
from epigram.runtime.auth import create_key
from epigram.types import Delta, Usage

TEST_PROFILE = "test"
TEST_TENANT = "test"
ALLOW_HOSTED_MARKER = "allow_hosted"

__all__ = ["TEST_PROFILE", "make_client", "make_mock", "running_app"]


def find_project_root(start: Path) -> Path:
    """The nearest directory at or above `start` that holds `epigram.toml`."""
    for candidate in (start, *start.parents):
        if (candidate / "epigram.toml").is_file():
            return candidate
    raise StartupError(f"no epigram.toml found at or above {start}; override the `epigram_root` fixture")


@asynccontextmanager
async def running_app(
    root: Path | str,
    *,
    profile: str = TEST_PROFILE,
    data_dir: Path | str | None = None,
    allow_hosted: bool = False,
) -> AsyncIterator[Epigram]:
    """Start the app at `root` (lifespan included) and shut it down on exit.

    With `data_dir` set, SQLite and the event log live there instead of the project's `epigram-data/`. Hosted model
    calls fail with F606 inside the block unless `allow_hosted` is True (they cost money).
    """
    env = dict(os.environ)
    if data_dir is not None:
        env["EPIGRAM__STORAGE__PATH"] = str(data_dir)
    with hosted_calls(allow_hosted):
        app = Epigram(root, config=load_config(Path(root), profile, env=env))
        app.asgi()
        await app.startup()
        try:
            yield app
        finally:
            await app.shutdown()


@asynccontextmanager
async def make_client(app: Epigram, *, scope: str = "admin") -> AsyncIterator[httpx.AsyncClient]:
    """An httpx client calling `app` in-process, sending a freshly created key of `scope` as a bearer token."""
    assert app.store is not None, "start the app first (see running_app)"
    raw, _ = await create_key(app.store, TEST_TENANT, scope=scope)
    transport = httpx.ASGITransport(app=app.asgi())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers={"Authorization": f"Bearer {raw}"}
    ) as client:
        yield client


def make_mock(app: Epigram, name: str, script: Sequence[str | Delta] | None = None, **kwargs: Any) -> MockModel:
    """Replace model `name` with a scripted `MockModel`. Strings become text deltas; a terminal "stop" delta is
    appended unless the script already ends with a finish reason. `delay_s` and `fail` pass through.

    A model with a canary (`canary_weight` of tenants are routed to it) is covered too: the canary gets the same
    script, so the test does not depend on the arm its tenant falls on. Mocking the canary by its own name wins."""
    assert app.registry is not None, "start the app first (see running_app)"
    cfg = app.config.models.get(name)
    if cfg is None:
        raise StartupError(f"unknown model {name!r}; defined models: {', '.join(sorted(app.config.models)) or 'none'}")
    deltas: list[Delta] | None = None
    if script is not None:
        deltas = [Delta(text=item) if isinstance(item, str) else item for item in script]
        if not any(d.finish_reason for d in deltas):
            deltas.append(Delta(finish_reason="stop", usage=Usage(tokens_in=1, tokens_out=len(deltas))))
    model = MockModel(name, cfg, script=deltas, **kwargs)
    app.registry.override(name, model)
    explicit = app.__dict__.setdefault("_epigram_mocked_models", set())
    explicit.add(name)
    if cfg.canary and cfg.canary not in explicit:
        app.registry.override(cfg.canary, MockModel(cfg.canary, app.config.models[cfg.canary], script=deltas, **kwargs))
    return model


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", f"{ALLOW_HOSTED_MARKER}: let this test call hosted model providers (real calls cost money)"
    )
    HOSTED_GATE.armed, HOSTED_GATE.allowed = True, False  # epigram test and pytest_plugins: hosted calls blocked


def _allows_hosted(request: pytest.FixtureRequest) -> bool:
    return request.node.get_closest_marker(ALLOW_HOSTED_MARKER) is not None


@pytest.fixture(autouse=True)
def _epigram_hosted_gate(request: pytest.FixtureRequest) -> Iterator[None]:
    """Blocks hosted model calls for the test unless it is marked `allow_hosted` (decision R5)."""
    with hosted_calls(_allows_hosted(request)):
        yield


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def epigram_root(request: pytest.FixtureRequest) -> Path:
    return find_project_root(Path(str(request.path)).resolve().parent)


@pytest.fixture
async def epigram_app(epigram_root: Path, tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[Epigram]:
    async with running_app(epigram_root, data_dir=tmp_path / "epigram-data", allow_hosted=_allows_hosted(request)) as app:
        yield app


@pytest.fixture
async def client(epigram_app: Epigram) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(epigram_app) as c:
        yield c


@pytest.fixture
def mock_model(epigram_app: Epigram) -> Callable[..., MockModel]:
    def install(name: str, script: Sequence[str | Delta] | None = None, **kwargs: Any) -> MockModel:
        return make_mock(epigram_app, name, script, **kwargs)

    return install
