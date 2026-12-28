"""Decision A23: batched usage rows (flushed every 250 ms and at close) and the 1 s API key cache, on real SQLite.

Covers: rows reach the table within the flush interval and at close, in-process budgets and reports see rows not yet
written, a revoke in this process takes effect at once, another process (a second store on the same database) may
accept a revoked key until its cache entry expires, and a request through the pipeline lands in `epigram costs` and
in what `epigram purge` reports after the server stops.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, PipelineHarness, chat_body, write_app
from epigram.config import load_config
from epigram.errors import HTTPError
from epigram.runtime.auth import authenticate, create_key
from epigram.runtime.budgets import LocalBudgets
from epigram.storage import sqlite as sqlite_mod
from epigram.storage.sqlite import SqliteStore
from starlette.testclient import TestClient

EPIGRAM = str(Path(sys.executable).parent / "epigram")
DAY = date(2026, 12, 22)


def raw_rows(db: Path) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT key_id, model, requests, tokens_in, cost_usd FROM usage_daily ORDER BY model").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


async def new_key(store: SqliteStore, tenant: str = "acme"):
    t = await store.ensure_tenant(tenant)
    return await store.create_key(t.id, "api", "default", os.urandom(32), "ep_testonl")


def test_usage_flushed_within_interval(tmp_path):
    db = tmp_path / "m.db"

    async def go():
        store = SqliteStore(db)
        k = await new_key(store)
        t0 = time.monotonic()
        await store.add_usage(k.id, DAY, "fast", "/chat", 1, 10, 5, 0.25)
        await store.add_usage(k.id, DAY, "fast", "/chat", 1, 10, 5, 0.25)  # same row: summed in the batch
        assert raw_rows(db) == []  # batched, not written per request
        while not raw_rows(db) and time.monotonic() - t0 < 2.0:
            await asyncio.sleep(0.01)
        waited = time.monotonic() - t0
        rows = raw_rows(db)
        await store.close()
        return k.id, rows, waited

    key_id, rows, waited = asyncio.run(go())
    assert rows == [(key_id, "fast", 2, 20, 0.5)]
    assert waited < 0.25 + 0.2, waited  # the 250 ms interval plus scheduling slack


def test_usage_flushed_at_close(tmp_path):
    db = tmp_path / "m.db"

    async def go():
        store = SqliteStore(db)
        k = await new_key(store)
        await store.add_usage(k.id, DAY, "smart", "/chat", 3, 30, 15, 1.5)
        await store.close()  # well before the 250 ms timer
        return k.id

    key_id = asyncio.run(go())
    assert raw_rows(db) == [(key_id, "smart", 3, 30, 1.5)]
    with pytest.raises(RuntimeError):
        asyncio.run(_closed_add(db))


async def _closed_add(db: Path) -> None:
    store = SqliteStore(db)
    await store.close()
    await store.add_usage("x", DAY, "m", "/r", 1, 1, 1, 0.0)  # a closed store takes no more rows


def test_spend_and_usage_include_pending_rows(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        k = await new_key(store)
        today = datetime.now(UTC).date()
        await store.add_usage(k.id, today, "fast", "/chat", 1, 10, 5, 0.75)
        spend = await store.spend(k.id, today)  # not yet flushed by the timer
        rows = await store.usage(today, "model")
        await store.close()
        return spend, rows

    spend, rows = asyncio.run(go())
    assert spend == pytest.approx(0.75)
    assert rows[0]["model"] == "fast" and rows[0]["requests"] == 1


def test_budget_counts_pending_usage(tmp_path):
    root = write_app(tmp_path / "p", BASE_TOML.replace("budget_usd_per_day = 100.0", "budget_usd_per_day = 1.0"), {})
    config = load_config(root)

    async def go():
        store = SqliteStore(tmp_path / "m.db")
        k = await new_key(store)
        today = datetime.now(UTC).date()
        # Another request in this process recorded 0.9 USD; its row is still in the batch.
        await store.add_usage(k.id, today, "fast", "/chat", 1, 10, 5, 0.9)
        budgets = LocalBudgets(store, config)  # empty spend cache: loads from the store
        await budgets.check(k.id, "default", 0.05)  # 0.95 <= 1.0
        with pytest.raises(HTTPError) as exc:
            await budgets.check(k.id, "default", 0.2)  # 1.1 > 1.0
        await store.close()
        return exc.value

    err = asyncio.run(go())
    assert err.status == 402 and err.code == "budget_exceeded"


def test_revoke_takes_effect_at_once_in_process(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        raw, key = await create_key(store, "acme")
        header = f"Bearer {raw}"
        assert (await authenticate(store, header)).key.id == key.id  # now cached
        assert await store.revoke_key(key.id)
        with pytest.raises(HTTPError) as exc:
            await authenticate(store, header)
        await store.close()
        return exc.value

    err = asyncio.run(go())
    assert err.status == 401 and err.message == "API key revoked"


def test_other_process_cache_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_mod, "KEY_CACHE_S", 0.3)

    async def go():
        db = tmp_path / "m.db"
        server = SqliteStore(db)  # the serving process
        admin = SqliteStore(db)  # another process, such as `epigram keys revoke`
        raw, key = await create_key(server, "acme")
        header = f"Bearer {raw}"
        await authenticate(server, header)  # cached in the server
        assert await admin.revoke_key(key.id)
        still = (await authenticate(server, header)).key.id  # accepted until the entry expires
        await asyncio.sleep(0.35)
        with pytest.raises(HTTPError) as exc:
            await authenticate(server, header)
        await server.close()
        await admin.close()
        return still == key.id, exc.value

    accepted, err = asyncio.run(go())
    assert accepted
    assert err.status == 401 and err.message == "API key revoked"


def test_unknown_keys_are_not_cached(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        assert await store.find_key_by_hash(b"\x00" * 32) is None
        n = len(store._keys)
        await store.close()
        return n

    assert asyncio.run(go()) == 0


def epigram(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=dict(os.environ), capture_output=True, text=True,
                          timeout=120)


def test_pipeline_usage_in_costs_and_purge_after_shutdown(tmp_path):
    root = write_app(tmp_path / "app", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})
    h = PipelineHarness(root)
    with TestClient(h.app) as client:
        key = h.key(client, "acme")
        for _ in range(3):
            r = client.post("/chat", json=chat_body(stream=False), headers={"Authorization": f"Bearer {key}"})
            assert r.status_code == 200, r.text
    # The lifespan closed the store: the batch is written.
    costs = epigram("costs", "--by", "tenant", "--json", cwd=root)
    assert costs.returncode == 0, costs.stderr
    rows = json.loads(costs.stdout)["data"]["rows"]
    assert [(r["tenant"], r["requests"]) for r in rows] == [("acme", 3)]
    res = epigram("purge", "--tenant", "acme", "--json", "--yes", cwd=root)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["data"]["usage_rows_kept"] >= 1  # usage rows are kept for billing
