"""Storage protocols, SQLite store with migrations, event-log sink (real files under tmp_path)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import date

import pytest
from epigram import _core
from epigram.storage.base import ApiKey, EventSink, MetadataStore, Tenant
from epigram.storage.eventlog import EvlogSink
from epigram.storage.sqlite import SqliteStore, migrations


def run(coro):
    return asyncio.run(coro)


async def _store_with_key(path, scope="api"):
    store = SqliteStore(path)
    tenant = await store.ensure_tenant("acme")
    key = await store.create_key(tenant.id, scope, "default", b"h" * 32, "ep_abcdefg")
    return store, tenant, key


def test_migrations_apply_once(tmp_path):
    db = tmp_path / "data" / "metadata.db"

    async def go():
        for _ in range(2):
            store = SqliteStore(db)
            await store.ensure_tenant("acme")
            await store.close()

    run(go())
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT version FROM schema_version").fetchall() == [(v,) for v, _, _ in migrations()]
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"schema_version", "tenants", "api_keys", "usage_daily"} <= tables
        assert conn.execute("SELECT count(*) FROM tenants").fetchone()[0] == 1
    finally:
        conn.close()


def test_create_and_find_key(tmp_path):
    async def go():
        store, tenant, key = await _store_with_key(tmp_path / "m.db")
        assert isinstance(store, MetadataStore)
        assert isinstance(tenant, Tenant) and tenant.name == "acme"
        assert await store.ensure_tenant("acme") == tenant
        assert isinstance(key, ApiKey)
        assert (key.tenant_id, key.scope, key.limits_profile, key.prefix, key.revoked_at) == (
            tenant.id, "api", "default", "ep_abcdefg", None,
        )
        found = await store.find_key_by_hash(b"h" * 32)
        assert found == (key, tenant)
        assert await store.find_key_by_hash(b"x" * 32) is None
        assert await store.list_keys() == [key]
        assert await store.list_keys(tenant.id) == [key]
        assert await store.list_keys("nope") == []
        await store.close()

    run(go())


def test_key_hash_unique_constraint(tmp_path):
    async def go():
        store, tenant, _ = await _store_with_key(tmp_path / "m.db")
        with pytest.raises(sqlite3.IntegrityError):
            await store.create_key(tenant.id, "admin", "default", b"h" * 32, "ep_other00")
        with pytest.raises(sqlite3.IntegrityError):
            await store.create_key(tenant.id, "root", "default", b"z" * 32, "ep_other00")
        assert len(await store.list_keys()) == 1
        await store.close()

    run(go())


def test_revoke_key(tmp_path):
    async def go():
        store, _, key = await _store_with_key(tmp_path / "m.db")
        assert await store.revoke_key(key.id) is True
        assert await store.revoke_key(key.id) is False  # already revoked
        assert await store.revoke_key("missing") is False
        found = await store.find_key_by_hash(b"h" * 32)
        assert found is not None and found[0].revoked_at is not None
        await store.close()

    run(go())


def test_add_usage_upserts(tmp_path):
    async def go():
        store, _, key = await _store_with_key(tmp_path / "m.db")
        day = date(2026, 12, 21)
        await store.add_usage(key.id, day, "fast", "/chat", 1, 10, 5, 0.25)
        await store.add_usage(key.id, day, "fast", "/chat", 1, 20, 7, 0.5)
        await store.close()

    run(go())
    conn = sqlite3.connect(tmp_path / "m.db")
    rows = conn.execute("SELECT day, model, route, requests, tokens_in, tokens_out, cost_usd FROM usage_daily").fetchall()
    conn.close()
    assert rows == [("2026-12-21", "fast", "/chat", 2, 30, 12, 0.75)]


def test_spend_since(tmp_path):
    async def go():
        store, tenant, key = await _store_with_key(tmp_path / "m.db")
        other = await store.create_key(tenant.id, "api", "default", b"o" * 32, "ep_other00")
        await store.add_usage(key.id, date(2026, 12, 1), "fast", "/chat", 1, 1, 1, 1.0)
        await store.add_usage(key.id, date(2026, 12, 20), "fast", "/chat", 1, 1, 1, 2.0)
        await store.add_usage(key.id, date(2026, 12, 21), "slow", "/gen", 1, 1, 1, 4.0)
        await store.add_usage(other.id, date(2026, 12, 21), "fast", "/chat", 1, 1, 1, 8.0)
        assert await store.spend(key.id, date(2026, 12, 20)) == pytest.approx(6.0)
        assert await store.spend(key.id, date(2026, 12, 1)) == pytest.approx(7.0)
        assert await store.spend(key.id, date(2026, 12, 22)) == 0.0
        assert await store.spend("missing", date(2026, 1, 1)) == 0.0
        await store.close()

    run(go())


def test_usage_by_model_and_route(tmp_path):
    async def go():
        store, _, key = await _store_with_key(tmp_path / "m.db")
        t2 = await store.ensure_tenant("beta")
        k2 = await store.create_key(t2.id, "api", "default", b"o" * 32, "ep_other00")
        d = date(2026, 12, 21)
        await store.add_usage(key.id, d, "fast", "/chat", 2, 10, 5, 1.0)
        await store.add_usage(key.id, d, "slow", "/gen", 1, 1, 1, 0.5)
        await store.add_usage(k2.id, d, "fast", "/gen", 1, 3, 3, 0.25)
        await store.add_usage(k2.id, date(2026, 1, 1), "fast", "/gen", 9, 9, 9, 9.0)  # before `since`

        by_model = await store.usage(date(2026, 12, 1), by="model")
        assert by_model == [
            {"model": "fast", "requests": 3, "tokens_in": 13, "tokens_out": 8, "cost_usd": 1.25, "units": 0.0, "cache_hits": 0,
             "saved_usd": 0.0},
            {"model": "slow", "requests": 1, "tokens_in": 1, "tokens_out": 1, "cost_usd": 0.5, "units": 0.0, "cache_hits": 0,
             "saved_usd": 0.0},
        ]
        by_route = await store.usage(date(2026, 12, 1), by="route")
        assert [(r["route"], r["requests"]) for r in by_route] == [("/chat", 2), ("/gen", 2)]
        by_tenant = await store.usage(date(2026, 12, 1), by="tenant")
        assert [(r["tenant"], r["cost_usd"]) for r in by_tenant] == [("acme", 1.5), ("beta", 0.25)]
        by_key = await store.usage(date(2026, 12, 1), by="key")
        assert {r["key"]: r["prefix"] for r in by_key} == {key.id: key.prefix, k2.id: k2.prefix}
        with pytest.raises(ValueError):
            await store.usage(date(2026, 12, 1), by="nope")  # type: ignore[arg-type]
        await store.close()

    run(go())


def test_evlog_sink_writes_and_reads_back(tmp_path):
    log_dir = tmp_path / "events"

    async def go():
        sink = EvlogSink(log_dir, 1 << 20)
        assert isinstance(sink, EventSink)
        for i in range(3):
            sink.write({"request_id": f"r{i}", "text": "héllo", "n": i})
        await sink.flush()
        records = list(_core.EventLogReader.open(str(log_dir)))
        assert [json.loads(r[1])["request_id"] for r in records] == ["r0", "r1", "r2"]
        assert records[0][0] == 1  # EV_REQUEST
        assert records[0][1] == '{"request_id":"r0","text":"héllo","n":0}'  # compact separators
        sink.write({"request_id": "r3"})
        await sink.close()  # close flushes

    run(go())
    assert [json.loads(r[1])["request_id"] for r in _core.EventLogReader.open(str(log_dir))] == ["r0", "r1", "r2", "r3"]


def test_sink_write_never_raises_after_close(tmp_path):
    async def go():
        sink = EvlogSink(tmp_path / "events", 1 << 20)
        await sink.close()
        sink.write({"a": 1})
        sink.write({"bad": object()})  # not JSON-serializable
        assert sink.failures == 2
        await sink.flush()
        await sink.close()

    run(go())
    open_sink = EvlogSink(tmp_path / "events2", 1 << 20)
    open_sink.write({"bad": object()})
    assert open_sink.failures == 1
    run(open_sink.close())
