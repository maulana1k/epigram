"""`/cache`: the answer cache (`@cache`) and the prefix cache of local models.

Hits and misses come from the request records, so they outlive a restart of `epigram dev`. What is stored now comes from
the `cache_entries` table. The table holds a hash of the request, never its text or its route. So Studio looks for the
requests that can have stored an entry, by tenant, model, tokens, cost and time. It names the request only when exactly
one matches, and the route only when all matches have the same one. A cached answer is read on the server to know its model
and cost, and never sent to the page.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram import _core
from epigram.decorators import CACHE_ATTR
from epigram.errors import CoreError, HTTPError, StartupError
from epigram.runtime.cache import CachedResponse, cache_options
from epigram.runtime.guards import flagged, unchecked
from epigram.storage import events_dir
from epigram.storage.cache_sqlite import SqliteCacheStore
from epigram.storage.eventlog import EV_REQUEST
from epigram.studio.api._common import Endpoint, require_store, tenant_names
from epigram.studio.api._recorder import read

if TYPE_CHECKING:
    from epigram.app import Epigram

ENTRIES = 100  # stored answers listed, the last used first
MATCH = 2000  # the newest misses that an entry is compared with
MATCH_S = 1.0  # an answer is stored right after the response has ended


def routes(app: Epigram) -> list[Endpoint]:
    def cache_store() -> SqliteCacheStore:
        """The store the pipeline uses, so that its count of stored bytes stays right. It makes one on the first cached
        request; before that, a store of our own has nothing to get wrong."""
        store = getattr(app.pipeline, "cache_store", None)
        if store is None:
            return SqliteCacheStore(require_store(app), app.config.cache.max_bytes)
        if not isinstance(store, SqliteCacheStore):
            raise HTTPError(409, "conflict", "this app has a cache store of its own; Studio cannot clear it")
        return store

    async def api_cache(request: Request) -> Response:
        store = require_store(app)
        if app.sink is not None:
            await app.sink.flush()
        seen = await read(app, "cache_misses", {})
        per_route, reasons, misses = await asyncio.to_thread(_requests, events_dir(app.config), seen)
        stored = await store.run(_stored)
        names = await asyncio.to_thread(tenant_names, app.config)
        configured = _cached_routes(app)
        for name in configured:
            per_route.setdefault(name, _counts())
        for row in stored["list"]:
            row["request_id"], row["route"] = _match(row, misses)
            row["tenant"] = names.get(row["scope"])  # null: `public` or `shared`
            del row["tokens"], row["cost"]
        not_keyed = getattr(app.pipeline, "_uncached", set())
        return JSONResponse({
            "routes": [{"route": r, **c, "options": configured.get(r), "not_keyed": r in not_keyed}
                       for r, c in sorted(per_route.items())],
            "misses": reasons, "entries": stored, "max_bytes": app.config.cache.max_bytes, "prefix": _prefix(app),
        })

    async def api_clear(request: Request) -> Response:
        return JSONResponse({"removed": await cache_store().clear()})

    async def api_remove(request: Request) -> Response:
        try:
            body = await request.json()
            rowid, created_at = int(body["id"]), float(body["created_at"])
        except (ValueError, TypeError, KeyError, OverflowError):
            raise HTTPError(422, "invalid_request", "id and created_at are required") from None
        if not -(2**63) <= rowid < 2**63 or not await cache_store().remove(rowid, created_at):
            raise HTTPError(404, "not_found", "this entry is not in the cache any more")
        return JSONResponse({"removed": 1})

    return [
        Endpoint("GET", "/cache", api_cache),
        Endpoint("POST", "/cache/clear", api_clear),
        Endpoint("POST", "/cache/remove", api_remove),
    ]


def _cached_routes(app: Epigram) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for spec in app.routes:
        opts = cache_options(getattr(spec.handler, CACHE_ATTR, None), spec.kind, app.config)
        if opts is not None:
            out[spec.path] = {"ttl_s": opts.ttl_s, "per_tenant": opts.per_tenant}
    return out


def _counts() -> dict[str, Any]:
    return {"hits": 0, "misses": 0, "saved_usd": 0.0}


def not_stored(rec: dict[str, Any]) -> str | None:
    """Why the answer of a miss was not stored, from its record: the rules of `Pipeline._cacheable`, in the words of the dev
    recorder. None: nothing is recorded against it. That does not prove that it was stored: the record has no field for an
    answer larger than the whole cache, or for an agent run that used no tool."""
    if rec.get("cancelled"):
        return "cut_off"
    if rec.get("error_code") or rec.get("status") != 200:
        return "error"
    if flagged(rec.get("guard")) or unchecked(rec.get("guard")):
        return "guard"
    if any(s.get("name") == "epigram.tool" for s in (rec.get("trace") or {}).get("spans", ())):
        return "agent_run"
    if (rec.get("finish_reason") or "stop") not in ("stop", "length"):
        return "finish_reason"
    return None


def _requests(directory: Path, seen: Mapping[str, dict[str, Any]]) -> tuple[
        dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Per route the hits, misses and money saved; why requests missed, the most frequent reason first; the misses that
    were stored. `seen`: what the dev recorder knows of the latest misses."""
    per_route: dict[str, dict[str, Any]] = {}
    reasons: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    misses: deque[dict[str, Any]] = deque(maxlen=MATCH)
    if not directory.exists():
        return per_route, [], []
    try:
        reader = _core.EventLogReader.open(str(directory), 0)
    except CoreError:
        return per_route, [], []
    while True:
        try:
            for type_, text, _seg, _off in reader:
                if type_ != EV_REQUEST:
                    continue
                try:
                    rec = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("cache") not in ("exact", "miss"):
                    continue
                hit = rec["cache"] == "exact"
                counts = per_route.setdefault(str(rec.get("route")), _counts())
                counts["hits" if hit else "misses"] += 1
                counts["saved_usd"] += float(rec.get("saved_usd") or 0.0)
                if hit:
                    continue
                known = seen.get(str(rec.get("request_id")), {})
                why = not_stored(rec) or known.get("not_stored")
                # An answer that is never stored explains the miss of the next request too, so it goes first.
                key = (None, why) if why and why != "no_cache_key" else (known.get("reason") or "no_entry", None)
                row = reasons.setdefault(key, {"reason": key[0], "not_stored": key[1], "count": 0})
                row |= {"count": row["count"] + 1, "request_id": rec.get("request_id"), "ts": rec.get("ts")}
                if why is None:
                    misses.append({k: rec.get(k) for k in ("request_id", "route", "tenant_id", "model", "ts",
                                                           "latency_ms", "tokens_in", "tokens_out", "cost_usd")})
            break
        except CoreError as exc:
            if exc.code != "Corrupt":
                break
            # damage inside the file is reported once by the reader; go on after it
    return per_route, sorted(reasons.values(), key=lambda r: -r["count"]), list(misses)


def _stored(conn: sqlite3.Connection) -> dict[str, Any]:
    count, size = conn.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM cache_entries").fetchone()
    rows = []
    for rowid, scope, size_, created, expires, used, raw in conn.execute(
            "SELECT rowid, scope, size, created_at, expires_at, last_used_at, value FROM cache_entries "
            "ORDER BY last_used_at DESC, rowid DESC LIMIT ?", (ENTRIES,)):
        try:
            v = CachedResponse.from_bytes(bytes(raw))
        except (ValueError, KeyError, TypeError):
            v = CachedResponse(model="", cost_usd=0.0)  # unreadable: the next request replaces it
        rows.append({"id": rowid, "scope": scope, "size": size_, "created_at": created, "expires_at": expires,
                     "last_used_at": used, "model": v.model, "saves_usd": v.cost_usd,
                     "tokens": (v.tokens_in, v.tokens_out), "cost": v.cost_usd})
    return {"count": count, "bytes": size, "list": rows, "limit": ENTRIES}


def _match(entry: dict[str, Any], misses: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """The request that can have stored this entry and its route. Null when there is no such request or more than one; the
    route is still named when all of them went to the same one."""
    found = []
    for m in misses:
        ended = (float(m["ts"] or 0) + float(m["latency_ms"] or 0)) / 1000
        if (abs(entry["created_at"] - ended) <= MATCH_S and m["model"] == entry["model"]
                and (m["tokens_in"], m["tokens_out"]) == entry["tokens"] and m["cost_usd"] == entry["cost"]
                and (entry["scope"] == "shared" or (m["tenant_id"] or "public") == entry["scope"])):
            found.append(m)
    if len({m["route"] for m in found}) != 1:
        return None, None
    return found[0]["request_id"] if len(found) == 1 else None, found[0]["route"]


def _prefix(app: Epigram) -> list[dict[str, Any]]:
    """The prefix cache of each local model, since the app started. `stats` is null while a model is not loaded."""
    reg = app.registry
    out = []
    for name in sorted(reg.local_models()) if reg is not None else []:
        cfg = app.config.models[name]
        try:
            stats = reg.engine_info(name)["stats"] or {}  # type: ignore[union-attr]
        except (StartupError, CoreError):
            stats = {}
        out.append({"model": name, "on": cfg.prefix_cache and not cfg.embedding, "loaded": bool(stats),
                    "hits": stats.get("prefix_hits", 0), "misses": stats.get("prefix_misses", 0),
                    "tokens_reused": stats.get("prefix_tokens_reused", 0)})
    return out
