"""Exact cache through the real pipeline, real SQLite and real event logs.

Routes count their handler calls in `app/services/counter.py`, so a hit is proven by the count staying put. Answers
echo the prompt so per-tenant content can be told apart. Personal data: none (markers only).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from _harness import BASE_TOML, CHAT_ROUTE, PipelineHarness, chat_body, parse_sse, read_events, write_app
from epigram.errors import StartupError
from epigram.runtime.cache import CachedResponse, cache_options, parse_duration
from starlette.testclient import TestClient

COUNTER = "CALLS: list[str] = []\n"

ECHO = """
from epigram import Chat, Context, cache, chat, stream
from app.services.counter import CALLS


@chat(model="fast")
@cache(ttl="1h")
async def post(req: Chat, ctx: Context) -> stream[str]:
    CALLS.append(req.last_user_text)
    if req.last_user_text == "fail-once" and CALLS.count("fail-once") == 1:
        raise RuntimeError("first call fails")
    async def gen():
        yield "answer to " + req.last_user_text
    return gen()
"""

MODEL = """
from epigram import Chat, Context, cache, chat, stream
from app.services.counter import CALLS


@cache({opts})
@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    CALLS.append(req.last_user_text)
    return ctx.model.stream(req.messages)
"""

GENERATE = """
from epigram import Context, Generate, Message, cache, generate
from app.services.counter import CALLS


@generate(model="fast")
@cache()
async def post(req: Generate, ctx: Context):
    CALLS.append(req.prompt)
    return await ctx.model.complete([Message(role="user", content=req.prompt)])
"""

PREDICT = """
from pydantic import BaseModel
from epigram import Context, cache, predict


class In(BaseModel):
    image_url: str


class Out(BaseModel):
    text: str


@predict("ocr", input=In, output=Out)
@cache(ttl="10m")
async def post(req: In, ctx: Context) -> Out:
    pred = await ctx.model.predict(req.model_dump())
    return Out(text=pred.output["text"])
"""

PREDICT_TOML = """
[providers.vision]
base_url = "https://example.test/v1"
protocol = "http"
api_key_env = "VISION_KEY"

[models.ocr]
provider = "vision"
endpoint = "/ocr"
price_per_call = 0.25
"""


def make(tmp_path: Path, routes: dict[str, str], toml: str = "") -> PipelineHarness:
    files = {"app/services/counter.py": COUNTER, **{f"app/routes/{k}.py": v for k, v in routes.items()}}
    return PipelineHarness(write_app(tmp_path / "proj", BASE_TOML + toml, files))


def calls() -> list[str]:
    return sys.modules["app.services.counter"].CALLS


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def cache_rows(root: Path) -> list[tuple]:
    con = sqlite3.connect(root / "epigram-data" / "metadata.db")
    try:
        return con.execute("SELECT scope, key, value, size FROM cache_entries ORDER BY created_at").fetchall()
    finally:
        con.close()


def span_names(rec: dict[str, Any]) -> list[str]:
    return [s["name"] for s in rec["trace"]["spans"]]


def test_exact_hit_skips_model(tmp_path):
    h = make(tmp_path, {"chat": MODEL.format(opts="")})
    with TestClient(h.app) as c:
        key = h.key(c)
        first = c.post("/chat", json=chat_body("q1"), headers=auth(key))
        second = c.post("/chat", json=chat_body("q1"), headers=auth(key))
        as_json = c.post("/chat", json=chat_body("q1", stream=False), headers=auth(key))
    assert calls() == ["q1"]  # the handler (and so the model) ran once
    ev1, ev2 = parse_sse(first.text), parse_sse(second.text)
    text = "".join(d["text"] for e, d in ev1 if e == "delta")
    assert text == "Hello from mock"
    # a hit replays as one delta plus done, with zero usage and cost
    assert [e for e, _ in ev2] == ["delta", "done"] and ev2[0][1]["text"] == text
    done = ev2[1][1]
    assert done["cost_usd"] == 0.0 and done["usage"]["tokens_out"] == 0 and done["finish_reason"] == "stop"
    assert done["request_id"] == second.headers["x-request-id"]
    assert second.headers["content-type"].startswith("text/event-stream")
    body = as_json.json()  # the stream flag is not part of the key: the same entry replays as JSON
    assert body["text"] == text and body["cost_usd"] == 0.0 and body["model"] == "fast"
    recs = [r for r in read_events(h.root) if r["route"] == "/chat"]
    assert [r["cache"] for r in recs] == ["miss", "exact", "exact"]
    cost = recs[0]["cost_usd"]
    assert cost > 0 and recs[1]["saved_usd"] == pytest.approx(cost) and recs[1]["cost_usd"] == 0.0
    assert "epigram.cache" in span_names(recs[1]) and "epigram.handler" not in span_names(recs[1])
    assert "epigram.model" not in span_names(recs[1]) and "epigram.budget" not in span_names(recs[1])
    assert "epigram.limits" in span_names(recs[1])  # the request bucket is still charged
    cache_span = next(s for s in recs[1]["trace"]["spans"] if s["name"] == "epigram.cache")
    assert cache_span["attrs"] == {"result": "exact"}
    con = sqlite3.connect(h.root / "epigram-data" / "metadata.db")
    row = con.execute("SELECT requests, tokens_out, cost_usd, cache_hits, saved_usd FROM usage_daily").fetchone()
    con.close()
    assert row[0] == 3 and row[1] == 3 and row[2] == pytest.approx(cost) and row[3] == 2
    assert row[4] == pytest.approx(2 * cost)
    assert h.metrics.counter("epigram_cache_requests_total") is not None
    assert "epigram_cache_requests_total" in h.metrics.render()


def test_key_covers_parameters_and_prompt_not_stored(tmp_path):
    h = make(tmp_path, {"chat": MODEL.format(opts="").replace('@chat(model="fast"', '@chat(model="fast", unsafe_client_system=True')})
    with TestClient(h.app) as c:
        key = h.key(c)
        c.post("/chat", json=chat_body("prompt-marker-7f3a"), headers=auth(key))
        c.post("/chat", json=chat_body("prompt-marker-7f3a", temperature=0.5), headers=auth(key))
        c.post("/chat", json=chat_body("prompt-marker-7f3a", max_tokens=5), headers=auth(key))
        c.post("/chat", json={"messages": [{"role": "system", "content": "s"},
                                           {"role": "user", "content": "prompt-marker-7f3a"}]}, headers=auth(key))
        c.post("/chat", json=chat_body("prompt-marker-7f3a", temperature=0.5), headers=auth(key))
    assert len(calls()) == 4  # every parameter or message change is a miss; the repeat is a hit
    rows = cache_rows(h.root)
    assert len(rows) == 4 and all(len(r[1]) == 32 for r in rows)
    assert all(b"prompt-marker-7f3a" not in bytes(r[2]) for r in rows)  # the input is only hashed


def test_per_tenant_isolation(tmp_path):
    h = make(tmp_path, {"chat": ECHO})
    with TestClient(h.app) as c:
        k1, k2 = h.key(c, "acme"), h.key(c, "globex")
        a = c.post("/chat", json=chat_body("same", stream=False), headers=auth(k1))
        b = c.post("/chat", json=chat_body("same", stream=False), headers=auth(k2))
        a2 = c.post("/chat", json=chat_body("same", stream=False), headers=auth(k1))
        b2 = c.post("/chat", json=chat_body("same", stream=False), headers=auth(k2))
    assert calls() == ["same", "same"]  # one miss per tenant, then one hit per tenant
    assert a.json()["text"] == b.json()["text"] == a2.json()["text"] == b2.json()["text"] == "answer to same"
    assert len({r[0] for r in cache_rows(h.root)}) == 2  # two scopes (tenant ids)
    assert [r["cache"] for r in read_events(h.root)] == ["miss", "miss", "exact", "exact"]


def test_shared_cache_per_tenant_false(tmp_path):
    h = make(tmp_path, {"chat": MODEL.format(opts="per_tenant=False")})
    with TestClient(h.app) as c:
        k1, k2 = h.key(c, "acme"), h.key(c, "globex")
        c.post("/chat", json=chat_body("x"), headers=auth(k1))
        c.post("/chat", json=chat_body("x"), headers=auth(k2))
    assert calls() == ["x"]
    assert [r[0] for r in cache_rows(h.root)] == ["shared"]


def test_ttl_expiry(tmp_path, monkeypatch):
    import epigram.storage.cache_sqlite as cs

    now = [1_000_000.0]
    monkeypatch.setattr(cs, "time", types.SimpleNamespace(time=lambda: now[0]))
    h = make(tmp_path, {"chat": MODEL.format(opts='ttl="30s"')})
    with TestClient(h.app) as c:
        key = h.key(c)
        c.post("/chat", json=chat_body("t"), headers=auth(key))
        now[0] += 29
        c.post("/chat", json=chat_body("t"), headers=auth(key))
        assert calls() == ["t"]
        now[0] += 2  # past the TTL
        c.post("/chat", json=chat_body("t"), headers=auth(key))
        assert calls() == ["t", "t"]
    assert [r["cache"] for r in read_events(h.root)] == ["miss", "exact", "miss"]
    assert len(cache_rows(h.root)) == 1  # the expired row was replaced


def test_lru_byte_budget(tmp_path):
    from epigram.storage.cache_sqlite import SqliteCacheStore
    from epigram.storage.sqlite import SqliteStore

    async def go() -> None:
        store = SqliteStore(tmp_path / "m.db")
        value = CachedResponse(model="fast", cost_usd=0.1, text="x" * 200)
        size = len(value.to_bytes()) + 32 + len("t1")
        cache = SqliteCacheStore(store, max_bytes=3 * size)
        keys = [bytes([i]) * 32 for i in range(5)]
        for k in keys[:3]:
            await cache.put("t1", k, value, 3600)
        assert await cache.get("t1", keys[0]) is not None  # keys[0] is now the most recently used
        await cache.put("t1", keys[3], value, 3600)  # evicts keys[1], the least recently used
        assert await cache.get("t1", keys[1]) is None
        assert await cache.get("t1", keys[0]) is not None and await cache.get("t1", keys[2]) is not None
        await cache.put("t1", keys[4], value, 3600)
        total = await store.run(lambda conn: conn.execute("SELECT SUM(size), COUNT(*) FROM cache_entries").fetchone())
        assert total[0] <= 3 * size and total[1] == 3
        big = CachedResponse(model="fast", cost_usd=0.1, text="y" * (4 * size))
        await cache.put("t1", b"b" * 32, big, 3600)  # larger than the budget: not stored
        assert await cache.get("t1", b"b" * 32) is None
        assert await cache.purge_tenant("t1") == 3
        await store.close()

    asyncio.run(go())


def test_failed_response_not_cached(tmp_path):
    h = make(tmp_path, {"chat": ECHO})
    with TestClient(h.app) as c:
        key = h.key(c)
        r1 = c.post("/chat", json=chat_body("fail-once", stream=False), headers=auth(key))
        r2 = c.post("/chat", json=chat_body("fail-once", stream=False), headers=auth(key))
        r3 = c.post("/chat", json=chat_body("fail-once", stream=False), headers=auth(key))
    assert r1.status_code == 500 and r2.status_code == 200 and r3.status_code == 200
    assert calls() == ["fail-once", "fail-once"]  # the failure was not stored; the success was
    assert [r["cache"] for r in read_events(h.root)] == ["miss", "miss", "exact"]


def test_failed_model_not_cached(tmp_path):
    from epigram.errors import UpstreamError
    from epigram.models.mock import MockModel
    from epigram.types import Delta

    h = make(tmp_path, {"chat": MODEL.format(opts="")})
    with TestClient(h.app) as c:
        key = h.key(c)
        for name in ("fast", "backup"):
            h.registry.override(name, MockModel(name, h.config.models[name],
                                                fail=UpstreamError("down", retryable=True)))
        down = c.post("/chat", json=chat_body("down", stream=False), headers=auth(key))
        # a stream that fails after its first delta: the partial answer is never stored
        h.registry.override("fast", MockModel("fast", h.config.models["fast"], script=[Delta(text="part")],
                                              fail=UpstreamError("cut", retryable=False, before_first_token=False)))
        cut = c.post("/chat", json=chat_body("cut"), headers=auth(key))
    assert down.status_code == 503
    assert [e for e, _ in parse_sse(cut.text)][-1] == "error"
    assert cache_rows(h.root) == []


def test_generate_and_predict_hits(tmp_path, monkeypatch):
    monkeypatch.setenv("VISION_KEY", "test-key-not-real")
    h = make(tmp_path, {"gen": GENERATE, "ocr": PREDICT}, PREDICT_TOML)
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": "scanned"})

    with TestClient(h.app) as c:
        h.http._transport = httpx.MockTransport(upstream)
        key = h.key(c)
        g1 = c.post("/gen", json={"prompt": "p", "stream": False}, headers=auth(key))
        g2 = c.post("/gen", json={"prompt": "p", "stream": False}, headers=auth(key))
        p1 = c.post("/ocr", json={"image_url": "u1"}, headers=auth(key))
        p2 = c.post("/ocr", json={"image_url": "u1"}, headers=auth(key))
        p3 = c.post("/ocr", json={"image_url": "u2"}, headers=auth(key))
    assert calls() == ["p"] and g1.json()["text"] == g2.json()["text"] and g2.json()["cost_usd"] == 0.0
    assert len(seen) == 2  # u1 once, u2 once
    assert p1.json()["output"] == p2.json()["output"] == {"text": "scanned"}
    assert p1.json()["cost_usd"] == pytest.approx(0.25) and p2.json()["cost_usd"] == 0.0
    assert set(p2.json()) == {"output", "usage", "cost_usd", "request_id"} and p3.status_code == 200
    recs = [r for r in read_events(h.root) if r["route"] == "/ocr"]
    assert [r["cache"] for r in recs] == ["miss", "exact", "miss"]
    assert recs[1]["saved_usd"] == pytest.approx(0.25) and recs[1]["model"] == "ocr"


def test_uncached_route_record_has_no_cache(tmp_path):
    h = make(tmp_path, {"chat": CHAT_ROUTE})
    with TestClient(h.app) as c:
        key = h.key(c)
        c.post("/chat", json=chat_body("a"), headers=auth(key))
        c.post("/chat", json=chat_body("a"), headers=auth(key))
    recs = read_events(h.root)
    assert [r["cache"] for r in recs] == [None, None] and all("saved_usd" not in r for r in recs)
    assert all("epigram.cache" not in span_names(r) for r in recs)


def test_costs_shows_saved(tmp_path, capsys):
    from epigram.cli.main import main

    h = make(tmp_path, {"chat": MODEL.format(opts="")})
    with TestClient(h.app) as c:
        key = h.key(c)
        for _ in range(4):
            c.post("/chat", json=chat_body("c"), headers=auth(key))
    cost = read_events(h.root)[0]["cost_usd"]
    capsys.readouterr()
    assert main(["--root", str(h.root), "costs", "--by", "route", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["data"]["rows"][0]
    assert row["route"] == "/chat" and row["requests"] == 4 and row["cache_hits"] == 3
    assert row["hit_rate"] == 0.75 and row["saved_usd"] == pytest.approx(3 * cost)
    assert row["cost_usd"] == pytest.approx(cost)
    assert main(["--root", str(h.root), "costs", "--by", "route"]) == 0
    out = capsys.readouterr().out
    assert "CACHE HITS" in out and "SAVED USD" in out and "75.0%" in out


def test_purge_hook_deletes(tmp_path, capsys, monkeypatch):
    from epigram.cli.main import main

    h = make(tmp_path, {"chat": ECHO})
    with TestClient(h.app) as c:
        k1, k2 = h.key(c, "acme"), h.key(c, "globex")
        c.post("/chat", json=chat_body("acme-cache-marker", stream=False), headers=auth(k1))
        c.post("/chat", json=chat_body("globex-cache-marker", stream=False), headers=auth(k2))
    assert len(cache_rows(h.root)) == 2
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    capsys.readouterr()
    assert main(["--root", str(h.root), "purge", "--tenant", "acme", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["deleted"]["cache_entries"] == 1
    assert len(cache_rows(h.root)) == 2
    assert main(["--root", str(h.root), "purge", "--tenant", "acme", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["deleted"]["cache_entries"] == 1
    rows = cache_rows(h.root)
    assert len(rows) == 1 and b"globex-cache-marker" in bytes(rows[0][2])
    db = b"".join(p.read_bytes() for p in (h.root / "epigram-data").glob("metadata.db*"))
    assert b"answer to acme-cache-marker" not in db  # secure_delete: no freed page keeps the cached text


def test_f405_and_options(tmp_path):
    from epigram.conventions.discovery import discover

    embed = """
from epigram import Context, EmbedRequest, cache, embed


@embed(model="fast")
@cache()
async def post(req: EmbedRequest, ctx: Context):
    return []
"""
    plain = """
from epigram import cache


@cache()
async def get():
    return {}
"""
    bad_ttl = MODEL.format(opts='ttl="soon"')
    no_exact = MODEL.format(opts="exact=False")
    for i, src in enumerate((embed, plain, bad_ttl, no_exact)):
        root = write_app(tmp_path / f"p{i}", BASE_TOML, {"app/services/counter.py": COUNTER, "app/routes/r.py": src})
        with pytest.raises(StartupError) as exc:
            discover(root)
        assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F405", str(exc.value)
    assert parse_duration("10m") == 600.0 and parse_duration("2d") == 172800.0
    assert cache_options({"exact": True, "ttl": None, "per_tenant": True}, "chat").ttl_s == 3600.0
    from epigram import cache

    def f():
        return None

    cache()(f)
    with pytest.raises(ValueError):
        cache()(f)  # applied twice


def test_check_reports_semantic_option_f402_and_shared_f804(tmp_path, capsys):
    from epigram.cli.main import main

    src = MODEL.format(opts="semantic=0.9, per_tenant=False")
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/services/counter.py": COUNTER, "app/routes/chat.py": src})
    capsys.readouterr()
    main(["--root", str(root), "check", "--json"])
    codes = {d["code"] for d in json.loads(capsys.readouterr().out.splitlines()[-1])["diagnostics"]}
    assert "F402" in codes and "F804" in codes, codes


def test_hit_still_charges_request_bucket(tmp_path):
    toml = "\n[limits.tight]\nrequests_per_min = 2\ntokens_per_min = 1000000\nbudget_usd_per_day = 100.0\n"
    h = make(tmp_path, {"chat": MODEL.format(opts="")}, toml)
    with TestClient(h.app) as c:
        key = h.key(c, limits="tight")
        codes = [c.post("/chat", json=chat_body("r"), headers=auth(key)).status_code for _ in range(3)]
    assert codes == [200, 200, 429] and calls() == ["r"]
    recs = read_events(h.root)
    assert [r["cache"] for r in recs] == ["miss", "exact", None]  # a rejected request is not counted as a hit
    assert "epigram_cache_requests_total" in h.metrics.render()


def test_migration_0003_applies_after_later_versions(tmp_path):
    """A database migrated before 0003 existed (0001, 0002, 0004, 0005 applied) still gets the cache table."""
    from epigram.storage.sqlite import SqliteStore, migrations

    db = tmp_path / "m.db"
    con = sqlite3.connect(db, isolation_level=None)
    for version, _name, sql in migrations():
        if version != 3:
            con.executescript(f"BEGIN;\n{sql}\n;INSERT INTO schema_version (version) VALUES ({version});\nCOMMIT;")
    con.close()
    assert [v for v, _, _ in migrations()][:5] == [1, 2, 3, 4, 5]

    async def go() -> list[int]:
        store = SqliteStore(db)
        versions = await store.run(lambda c: [r[0] for r in c.execute("SELECT version FROM schema_version")])
        found = await store.run(
            lambda c: c.execute("SELECT 1 FROM sqlite_master WHERE name = 'cache_entries'").fetchone())
        await store.close()
        assert found is not None
        return versions

    assert sorted(asyncio.run(go())) == [v for v, _, _ in migrations()]  # 0006 and later too
