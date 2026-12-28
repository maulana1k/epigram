"""Fixtures for the task checks (`<task>/check.py`). The finished project comes from EPIGRAM_BENCH_PROJECT.

epigram.testing provides `epigram_app` (the app started with the `test` profile and a temporary data directory),
`client` (admin key) and `mock_model`; `epigram_root` is overridden here to point at the project under test.
Helpers live in checklib.py.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from checklib import key_client
from epigram.app import Epigram

pytest_plugins = ["epigram.testing"]


@pytest.fixture
def epigram_root() -> Path:
    raw = os.environ.get("EPIGRAM_BENCH_PROJECT")
    if not raw:
        pytest.fail("EPIGRAM_BENCH_PROJECT is not set; run checks through bench/agent/run.py")
    return Path(raw).resolve()


@pytest.fixture
def project(epigram_root: Path) -> Path:
    return epigram_root


@pytest.fixture
async def api_client(epigram_app: Epigram) -> AsyncIterator[httpx.AsyncClient]:
    async with key_client(epigram_app) as c:
        yield c


@pytest.fixture
async def anon(epigram_app: Epigram) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=epigram_app.asgi())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
