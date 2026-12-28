"""20 parallel calls against a budget that fits 5 worst cases; at most 5 succeed (real SQLite, evlog)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from _harness import CHAT_ROUTE, write_app
from epigram.testing import make_client, make_mock, running_app

pytestmark = pytest.mark.anyio

# Worst case per call: input estimate (a few tokens at $1000/M) plus max_tokens 100 at $2000/M = about $0.20.
# $1.05 a day fits five worst cases, not six.
TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0

[limits.default]
requests_per_min = 1000
tokens_per_min = 1000000
budget_usd_per_day = 1.05
budget_usd_per_month = 1000.0
"""

ASK_ROUTE = """
from epigram import Context, Chat


async def post(req: Chat, ctx: Context):
    comp = await ctx.models["fast"].complete(req.messages, max_tokens=100)
    return {"text": comp.text}
"""


async def _parallel(client, path: str) -> list[int]:
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 100, "stream": False}
    rs = await asyncio.gather(*(client.post(path, json=body) for _ in range(20)))
    return [r.status_code for r in rs]


@pytest.mark.parametrize("path", ["/chat", "/ask"])  # an AI route, and a ctx.models call on a plain route
async def test_twenty_parallel_calls_budget_for_five(tmp_path: Path, path: str):
    root = write_app(tmp_path / "proj", TOML, {"app/routes/chat.py": CHAT_ROUTE, "app/routes/ask.py": ASK_ROUTE})
    async with running_app(root, data_dir=tmp_path / "data") as app, make_client(app) as client:
        make_mock(app, "fast", ["slow ", "answer"], delay_s=0.05)  # every call is still running when the next arrives
        codes = await _parallel(client, path)
        assert codes.count(200) == 5, codes
        assert codes.count(402) == 15, codes
        r = await client.post(path, json={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 100})
        # the five settled to their small real cost, so the reservations are released and calls pass again
        assert r.status_code == 200, r.text


ABANDON_ROUTE = """
from epigram import Context, Chat

KEPT = []  # keeps each abandoned stream alive, so only the request end (not the garbage collector) can close it


async def post(req: Chat, ctx: Context):
    stream = ctx.models["fast"].stream(req.messages, max_tokens=100)
    KEPT.append(stream)
    first = await stream.__anext__()  # reads one delta, then drops the stream without closing it
    return {"text": first.text}
"""

CANCEL_ROUTE = """
import anyio
from epigram import Context, Chat


async def post(req: Chat, ctx: Context):
    with anyio.move_on_after(0.02):
        await ctx.models["fast"].complete(req.messages, max_tokens=100)
    return {"text": "gave up"}
"""


async def test_abandoned_stream_releases_its_hold_at_request_end(tmp_path: Path):
    root = write_app(tmp_path / "proj", TOML, {"app/routes/abandon.py": ABANDON_ROUTE})
    async with running_app(root, data_dir=tmp_path / "data") as app, make_client(app) as client:
        make_mock(app, "fast", ["one ", "two ", "three"])
        body = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
        # Each request holds about $0.20 while its stream is open; $1.05 fits five. Held until GC, the sixth is a 402.
        codes = [(await client.post("/abandon", json=body)).status_code for _ in range(8)]
        assert codes == [200] * 8, codes
        assert await app.store.spend(_key_id(app), _today()) > 0  # the partial streams were recorded


async def test_cancelled_complete_records_the_input_estimate(tmp_path: Path):
    root = write_app(tmp_path / "proj", TOML, {"app/routes/cancel.py": CANCEL_ROUTE})
    async with running_app(root, data_dir=tmp_path / "data") as app, make_client(app) as client:
        make_mock(app, "fast", ["slow ", "answer"], delay_s=0.2)
        body = {"messages": [{"role": "user", "content": "a question of several words"}], "stream": False}
        r = await client.post("/cancel", json=body)
        assert r.status_code == 200 and r.json() == {"text": "gave up"}
        await app.store.flush_usage()
        spent = await app.store.spend(_key_id(app), _today())
        assert spent > 0  # the input estimate at $1000/M, not $0
        assert spent < 0.05  # and no output: max_tokens 100 at $2000/M would be $0.20


def _key_id(app) -> str:
    import sqlite3

    from epigram.storage import db_path

    with sqlite3.connect(db_path(app.config)) as conn:
        (key_id,) = conn.execute("SELECT id FROM api_keys ORDER BY created_at DESC LIMIT 1").fetchone()
    return key_id


def _today():
    from datetime import UTC, datetime

    return datetime.now(UTC).date()
