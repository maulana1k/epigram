"""The Data pages of epigram Studio: Database (decisions A48 and A51) and Cache, against a real SQLite file and event log."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path

import pytest
from _harness import BASE_TOML, chat_body, studio_js, write_app
from epigram import Epigram
from epigram.runtime.auth import hash_key
from epigram.runtime.cache import CachedResponse
from epigram.storage import db_path
from epigram.storage.cache_sqlite import SqliteCacheStore
from epigram.storage.sqlite import SqliteStore
from epigram.studio.api import database
from starlette.testclient import TestClient

STUDIO = {"X-Epigram-Studio": "1"}
CACHED = """
from epigram import Chat, Context, cache, chat, stream


@chat(model="fast")
@cache(ttl="1h")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""
PLAIN = CACHED.replace('@cache(ttl="1h")\n', "").replace("cache, ", "")


def make_app(tmp_path: Path) -> Epigram:
    return Epigram(write_app(tmp_path / "proj", BASE_TOML, {"app/routes/ask.py": CACHED, "app/routes/plain.py": PLAIN}),
                   profile="dev")


def client(app: Epigram) -> TestClient:
    return TestClient(app.asgi(), client=("127.0.0.1", 50000), base_url="http://localhost", headers=STUDIO)


def ask(c: TestClient, app: Epigram, text: str, path: str = "/ask") -> None:
    r = c.post(path, json=chat_body(text), headers={"Authorization": f"Bearer {app.dev_key}"})
    assert r.status_code == 200, r.text


def rows(c: TestClient, table: str, **params) -> dict:
    r = c.get("/_epigram/api/database/rows", params={"table": table, **params})
    assert r.status_code == 200, r.text
    return r.json()


def edit(app: Epigram, *statements: str) -> None:
    conn = sqlite3.connect(db_path(app.config))
    with conn:
        for sql in statements:
            conn.execute(sql)
    conn.close()


# ------------------------------------------------------------------ database


def test_database_lists_tables_columns_and_migrations(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        ask(c, app, "hello")
        d = c.get("/_epigram/api/database").json()
        tables = {t["name"]: t for t in d["tables"]}
        assert {"api_keys", "tenants", "jobs", "runs", "cache_entries"} <= set(tables)
        assert tables["api_keys"]["rows"] == 1 and tables["usage_daily"]["rows"] == 1 and tables["jobs"]["rows"] == 0
        sizes = [t["bytes"] for t in d["tables"]]  # all None when this SQLite is built without `dbstat`
        assert sizes == [None] * len(sizes) or d["bytes"] >= sum(sizes) > 0
        assert d["bytes"] > 0 and d["file"].endswith(".db") and not Path(d["file"]).is_absolute()
        assert d["migrations"] and all(m["applied"] and m["name"].endswith(".sql") for m in d["migrations"])
        got = rows(c, "api_keys")
        names = [x["name"] for x in got["columns"] if x["hidden"] is None]
        assert dict(zip(names, got["rows"][0], strict=True))["prefix"] and "key_hash" not in names
        main = sorted((x["main"], x["name"]) for x in got["columns"] if x["main"] is not None)
        assert [n for _, n in main] == ["prefix", "tenant_id", "scope", "limits_profile", "created_at"]
        assert sum(x["main"] is not None for x in rows(c, "tenants")["columns"]) == 3  # without a list of its own


def test_every_column_of_the_database_is_listed_or_has_a_reason(tmp_path):
    """A migration that adds a column makes this fail until somebody decides about it."""
    app = make_app(tmp_path)
    with client(app) as c:
        tables = {t["name"]: {x["name"]: x["hidden"] for x in t["columns"]} for t in c.get("/_epigram/api/database").json()["tables"]}
    assert set(tables) == set(database.SHOWN)
    for table, columns in tables.items():
        assert set(columns) == set(database.SHOWN[table]) | set(database.HIDDEN.get(table, {})), table
        assert not set(database.SHOWN[table]) & set(database.HIDDEN.get(table, {})), table
        assert set(database.MAIN.get(table, ())) <= set(database.SHOWN[table]), table  # the list has no hidden column
        assert len(database.MAIN.get(table, ())) <= database.MAIN_COLUMNS == 5, table
        assert database.NOT_LISTED not in columns.values(), table


def test_a_new_table_or_column_is_hidden_until_someone_lists_it(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        edit(app, "ALTER TABLE tenants ADD COLUMN surprise TEXT", "INSERT INTO tenants (id, name, created_at, surprise) "
             "VALUES ('t_x', 'Xeno', '2026-01-01T00:00:00Z', 'canary-column')", "CREATE TABLE brand_new (thing TEXT)",
             "INSERT INTO brand_new VALUES ('canary-table')")
        overview = c.get("/_epigram/api/database")
        tables = {t["name"]: t for t in overview.json()["tables"]}
        assert tables["brand_new"]["rows"] == 1  # the table is named and counted, no more
        assert [(x["hidden"], x["main"]) for x in tables["brand_new"]["columns"]] == [(database.NOT_LISTED, None)]
        assert {x["name"]: x["hidden"] for x in tables["tenants"]["columns"]}["surprise"] == database.NOT_LISTED
        new, tenants = rows(c, "brand_new"), rows(c, "tenants")
        assert new["rows"] == [] and any("Xeno" in r for r in tenants["rows"])
        assert "canary-" not in overview.text + str(new) + str(tenants)
        for params in ({"sort": "surprise"}, {"column": "surprise", "contains": "canary"}):
            r = c.get("/_epigram/api/database/rows", params={"table": "tenants", **params})
            assert r.status_code == 422 and "canary-" not in r.text


def test_sqlite_itself_refuses_a_hidden_column(tmp_path):
    app = make_app(tmp_path)

    def only_prefix(table: str, column: str) -> bool:
        return table == "api_keys" and column == "prefix"

    with client(app), database._open(db_path(app.config), only_prefix) as conn:
        assert conn.execute("SELECT prefix FROM api_keys").fetchall()
        for sql in ("SELECT key_hash FROM api_keys", "SELECT prefix FROM api_keys ORDER BY key_hash",
                    "SELECT prefix FROM api_keys WHERE key_hash > ''", "SELECT * FROM api_keys",
                    "DELETE FROM api_keys", "UPDATE api_keys SET prefix = 'x'", "ATTACH 'other.db' AS o",
                    "PRAGMA query_only = OFF"):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql).fetchall()


def test_secrets_and_user_texts_never_leave_the_database(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        ask(c, app, "hello")
        edit(app, "PRAGMA foreign_keys = OFF",
             "INSERT INTO feedback (tenant_id, request_id, key_id, score, label, correction, created_at, updated_at) "
             "VALUES ('t', 'r', 'k', 1, 'private-label', 'private-correction', '2026-01-01', '2026-01-01')")
        tables = [t["name"] for t in c.get("/_epigram/api/database").json()["tables"]]
        values = "".join(str(rows(c, t)["rows"]) for t in tables)
        digest = hash_key(app.dev_key)
        leaked = [part for part in (digest.hex(), str(digest), app.dev_key, "private-") if part in values]
        assert len(leaked) == 0  # the count, so that a failure does not print a key
        entry = rows(c, "cache_entries")
        assert entry["rows"] and {x["name"] for x in entry["columns"] if x["hidden"]} == {"key", "value"}


def test_database_rows_page_sort_and_filter(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        edit(app, *(f"INSERT INTO tenants (id, name, created_at) VALUES ('t{i:03}', 'n{i:03}', '2026-01-01')" for i in range(120)))
        name = [x["name"] for x in rows(c, "tenants")["columns"]].index("name")
        first, last = rows(c, "tenants", column="name", contains="N0"), rows(c, "tenants", column="name", contains="n0", page=1)
        assert len(first["rows"]) == database.PAGE_ROWS and first["more"] and len(last["rows"]) == 50 and not last["more"]
        assert rows(c, "tenants", sort="name", column="name", contains="n")["rows"][0][name] == "n000"
        assert rows(c, "tenants", sort="name", desc="1", column="name", contains="n1")["rows"][0][name] == "n119"
        assert rows(c, "tenants", column="name", contains="' OR 1=1 --")["rows"] == []
        for params, status in (({"table": "nope"}, 404), ({"table": "sqlite_master"}, 404), ({"table": "tenants", "page": "x"}, 422),
                               ({"table": "tenants", "sort": "id; DROP TABLE tenants"}, 422)):
            assert c.get("/_epigram/api/database/rows", params=params).status_code == status, params


def test_database_stops_a_slow_read(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    with client(app) as c:
        edit(app, "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200000) "
             "INSERT INTO tenants (id, name, created_at) SELECT 'x' || i, 'n' || i, '2026-01-01' FROM n")
        monkeypatch.setattr(database, "TIME_LIMIT_S", 0.002)
        got = rows(c, "tenants", column="name", contains="not there")
        assert got["timed_out"] and got["rows"] == []


# ------------------------------------------------------------------ cache


def test_cache_page_numbers_entries_and_reasons(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        for text in ("a", "a", "b"):
            ask(c, app, text)
        ask(c, app, "a", "/plain")
        r = c.get("/_epigram/api/cache")
        d = r.json()
        (route,) = d["routes"]
        assert (route["route"], route["hits"], route["misses"]) == ("/ask", 1, 2)
        assert route["saved_usd"] > 0 and route["options"]["ttl_s"] == 3600
        [miss] = d["misses"]
        assert (miss["reason"], miss["not_stored"], miss["count"]) == ("no_entry", None, 2) and miss["request_id"]
        assert not d["prefix"]  # no local model, so the page leaves that section out
        e = d["entries"]
        assert e["count"] == len(e["list"]) == 2 and e["bytes"] == sum(x["size"] for x in e["list"])
        assert all(x["model"] == "fast" and x["route"] == "/ask" for x in e["list"])
        assert not {"value", "key", "text", "output"} & set(e["list"][0])


def test_cache_page_never_shows_an_answer(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        ask(c, app, "zebra-question")
        conn = sqlite3.connect(db_path(app.config))
        value = CachedResponse.from_bytes(conn.execute("SELECT value FROM cache_entries").fetchone()[0])
        conn.close()
        assert value.text and value.text not in c.get("/_epigram/api/cache").text


@pytest.mark.parametrize(("record", "why"), [
    ({"status": 200, "finish_reason": "stop"}, None), ({"status": 200, "finish_reason": "length"}, None),
    ({"status": 200, "cancelled": True}, "cut_off"), ({"status": 503, "error_code": "upstream_unavailable"}, "error"),
    ({"status": 200, "finish_reason": "tool_calls"}, "finish_reason"),
    ({"status": 200, "trace": {"spans": [{"name": "epigram.tool"}]}}, "agent_run")])
def test_why_an_answer_was_not_stored(record, why):
    from epigram.studio.api.cache import not_stored

    assert not_stored(record) == why


def test_the_cache_page_says_why_requests_missed(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        ask(c, app, "a")
        edit(app, "UPDATE cache_entries SET expires_at = 1")
        ask(c, app, "a")
        d = c.get("/_epigram/api/cache").json()
        assert {(m["reason"], m["not_stored"], m["count"]) for m in d["misses"]} == {("no_entry", None, 1), ("expired", None, 1)}
        js = c.get("/_epigram/timeline.js").text
        for code in ("no_entry", "expired", "lookup_failed", "no_cache_key", "cut_off", "error", "guard", "agent_run", "finish_reason"):
            assert f"{code}: " in js, code  # each has its words


def test_an_entry_names_its_request_only_when_one_fits():
    from epigram.studio.api.cache import _match

    entry = {"created_at": 10.0, "model": "m", "tokens": (1, 2), "cost": 0.1, "scope": "t"}
    miss = {"ts": 9900, "latency_ms": 50, "model": "m", "tokens_in": 1, "tokens_out": 2, "cost_usd": 0.1, "tenant_id": "t",
            "request_id": "r1", "route": "/ask"}
    assert _match(entry, [miss]) == ("r1", "/ask")
    assert _match(entry, [miss, {**miss, "request_id": "r2"}]) == (None, "/ask")
    assert _match(entry, [miss, {**miss, "request_id": "r2", "route": "/other"}]) == (None, None)
    assert _match(entry, [{**miss, "tenant_id": "someone else"}, {**miss, "ts": 1000}]) == (None, None)


def test_clear_the_cache_and_one_entry(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        for text in ("a", "b", "c"):
            ask(c, app, text)
        listed = c.get("/_epigram/api/cache").json()["entries"]["list"]
        one = {"id": listed[0]["id"], "created_at": listed[0]["created_at"]}
        stale = {**one, "created_at": one["created_at"] - 5}
        assert c.post("/_epigram/api/cache/remove", json=stale).status_code == 404  # another entry took the row number
        assert c.post("/_epigram/api/cache/remove", json=one).json() == {"removed": 1}
        assert c.post("/_epigram/api/cache/remove", json=one).status_code == 404
        for bad in ({}, {"id": "x", "created_at": 1}, [1], {"id": 1e999, "created_at": 1}):
            assert c.post("/_epigram/api/cache/remove", content=json.dumps(bad)).status_code == 422, bad
        assert c.get("/_epigram/api/cache").json()["entries"]["count"] == 2
        assert c.post("/_epigram/api/cache/clear").json() == {"removed": 2}
        assert c.get("/_epigram/api/cache").json()["entries"]["count"] == 0
        ask(c, app, "a")
        (route,) = c.get("/_epigram/api/cache").json()["routes"]
        assert (route["hits"], route["misses"]) == (0, 4)  # it is really gone


def test_the_store_keeps_its_total_right_after_clear_and_remove(tmp_path):
    asyncio.run(_total_stays_right(tmp_path))


async def _total_stays_right(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "metadata.db")
    try:
        cache = SqliteCacheStore(store, 10_000)

        async def total() -> int:
            return (await store.run(lambda c: c.execute("SELECT COALESCE(SUM(size), 0) FROM cache_entries").fetchone()))[0]

        for i in range(4):
            await cache.put("t", f"k{i}", CachedResponse(model="fast", cost_usd=0.0, text="x" * 100), 60)
        assert cache._total == await total() > 0
        rowid, created = await store.run(lambda c: c.execute("SELECT rowid, created_at FROM cache_entries LIMIT 1").fetchone())
        assert await cache.remove(rowid, created) and not await cache.remove(rowid, created)
        await cache.put("t", "k9", CachedResponse(model="fast", cost_usd=0.0, text="x" * 100), 60)
        assert cache._total == await total()
        assert await cache.clear() == 4 and cache._total == await total() == 0
        await cache.put("t", "k1", CachedResponse(model="fast", cost_usd=0.0, text="x" * 100), 60)
        assert cache._total == await total() > 0
    finally:
        await store.close()


def test_a_change_needs_the_studio_header(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        ask(c, app, "a")
        del c.headers["X-Epigram-Studio"]
        for path in ("cache/clear", "cache/remove"):
            assert c.post(f"/_epigram/api/{path}").status_code == 403, path
        assert c.get("/_epigram/api/cache").json()["entries"]["count"] == 1


def test_data_pages_say_what_they_promise(tmp_path):
    with client(make_app(tmp_path)) as c:
        js = studio_js(c)
    for text in ("never shows a cached answer", "Secrets and texts of users are hidden", '"Clear the answer cache?"',
                 "which can cost money", "Delete this stored answer?"):
        assert text in js, text
    assert not re.search(r"innerHTML|insertAdjacentHTML|outerHTML|document\.write", js)
