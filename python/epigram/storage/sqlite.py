"""SQLite MetadataStore.

WAL mode, synchronous=NORMAL, foreign keys on. Every statement runs on one dedicated thread (a single-thread
executor), which owns the connection: writes are serialized there and reads share it (kept simple on purpose).

Decision A23 (gateway CPU budget kept at 1.4) removes the per-request SQLite work:

- Usage rows are batched: `add_usage` adds to an in-memory batch, written in one transaction at most
  `USAGE_FLUSH_S` (250 ms) later, and at `close()` (the app closes the store after the drain). `spend()` and `usage()`
  write the batch first, so budgets and reports in this process always include it. A crash can lose up to 250 ms of
  usage rows; the event log stays the crash-safe source of truth (every request record holds its key, route, model,
  usage and cost), so the rows can be rebuilt from it.
- API key lookups are cached for `KEY_CACHE_S` (1 s) in this process. `revoke_key` drops the key from this process's
  cache at once; other processes on the same database may accept a revoked key for up to 1 s.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from importlib import resources
from pathlib import Path
from typing import Any, Literal, TypeVar

from epigram.storage.base import ApiKey, Tenant

T = TypeVar("T")

log = logging.getLogger("epigram.storage")

USAGE_FLUSH_S = 0.25  # decision A23: usage rows are written at most this long after the request
KEY_CACHE_S = 1.0  # decision A23: API key lookups are cached this long per process
_KEY_CACHE_MAX = 10_000  # entries; the cache is cleared when it grows past this (many distinct keys)

PUBLIC_KEY_PREFIX = "public:"  # the synthetic budget identity of `unsafe_public` routes; never an api_keys id

_USAGE_UPSERT = (
    "INSERT INTO usage_daily (key_id, day, model, route, key_source, requests, tokens_in, tokens_out, "
    "cost_usd, units, cache_hits, saved_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (key_id, day, model, route, key_source) DO UPDATE SET "
    "requests = requests + excluded.requests, tokens_in = tokens_in + excluded.tokens_in, "
    "tokens_out = tokens_out + excluded.tokens_out, cost_usd = cost_usd + excluded.cost_usd, "
    "units = units + excluded.units, cache_hits = cache_hits + excluded.cache_hits, "
    "saved_usd = saved_usd + excluded.saved_usd"
)

# `unsafe_public` route spend (`public:` identities): kept apart from usage_daily, whose key_id is a real API key.
_PUBLIC_USAGE_UPSERT = _USAGE_UPSERT.replace("INSERT INTO usage_daily", "INSERT INTO public_usage_daily", 1)

_MIGRATION_RE = re.compile(r"^(\d{4})_[A-Za-z0-9_]+\.sql$")

_USAGE_SQL = {
    "key": (
        "SELECT u.key_id AS key, k.prefix AS prefix, {sums} FROM usage_daily u "
        "JOIN api_keys k ON k.id = u.key_id WHERE u.day >= ? GROUP BY u.key_id ORDER BY u.key_id"
    ),
    "tenant": (
        "SELECT t.name AS tenant, {sums} FROM usage_daily u JOIN api_keys k ON k.id = u.key_id "
        "JOIN tenants t ON t.id = k.tenant_id WHERE u.day >= ? GROUP BY t.id ORDER BY t.name"
    ),
    "model": "SELECT u.model AS model, {sums} FROM usage_daily u WHERE u.day >= ? GROUP BY u.model ORDER BY u.model",
    "route": "SELECT u.route AS route, {sums} FROM usage_daily u WHERE u.day >= ? GROUP BY u.route ORDER BY u.route",
    "day": "SELECT u.day AS day, {sums} FROM usage_daily u WHERE u.day >= ? GROUP BY u.day ORDER BY u.day",
    "key_source": (
        "SELECT u.key_source AS key_source, {sums} FROM usage_daily u WHERE u.day >= ? "
        "GROUP BY u.key_source ORDER BY u.key_source"
    ),
}
_SUMS = (
    "SUM(u.requests) AS requests, SUM(u.tokens_in) AS tokens_in, SUM(u.tokens_out) AS tokens_out, "
    "SUM(u.cost_usd) AS cost_usd, SUM(u.units) AS units, SUM(u.cache_hits) AS cache_hits, SUM(u.saved_usd) AS saved_usd"
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex


def migrations() -> list[tuple[int, str, str]]:
    """(version, file name, SQL) for every bundled migration, in order."""
    out = []
    for entry in resources.files("epigram.storage").joinpath("migrations").iterdir():
        m = _MIGRATION_RE.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.name, entry.read_text(encoding="utf-8")))
    return sorted(out)


def _key_from_row(row: sqlite3.Row) -> ApiKey:
    revoked = row["revoked_at"]
    return ApiKey(
        id=row["id"],
        tenant_id=row["tenant_id"],
        prefix=row["prefix"],
        scope=row["scope"],
        limits_profile=row["limits_profile"],
        revoked_at=datetime.fromisoformat(revoked) if revoked else None,
        dev=bool(row["dev"]),
    )


class SqliteStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="metadata-store")
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        # Usage batch (A23): (key_id, day, model, route, key_source) -> [requests, tokens_in, tokens_out, cost_usd,
        # units, cache_hits, saved_usd]. Guarded by _usage_lock (added on the event loop, written on the store thread).
        self._usage: dict[tuple[str, str, str, str, str], list[Any]] = {}
        self._usage_lock = threading.Lock()
        self._usage_timer: threading.Timer | None = None
        # Key cache (A23): key hash -> (expires at, monotonic clock; result). Used on the event loop only.
        self._keys: dict[bytes, tuple[float, tuple[ApiKey, Tenant]]] = {}
        self._keys_gen = 0  # bumped by revoke_key: a lookup that started before a revoke does not fill the cache

    # -- plumbing (runs on the store thread) --------------------------
    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, isolation_level=None)  # explicit transactions only
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            # Off while migrations run (a table that others point to can only be made again that way), then checked.
            conn.execute("PRAGMA foreign_keys=OFF")
            self._migrate(conn)
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
        return self._conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
        ).fetchone()
        applied: set[int] = set()
        if has_table:
            applied = {int(r[0]) for r in conn.execute("SELECT version FROM schema_version")}
        for version, _name, sql in migrations():
            # Every missing version is applied, also one numbered below the newest applied (a migration from a
            # parallel task merged later, such as 0003 after 0004); migrations do not depend on later ones.
            if version in applied:
                continue
            # One transaction per migration file, including its schema_version row.
            try:
                conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\n;INSERT INTO schema_version (version) VALUES ({int(version)});")
                broken = conn.execute("PRAGMA foreign_key_check").fetchone()
                if broken is not None:
                    raise sqlite3.IntegrityError(f"migration {version}: a row of {broken[0]} points to a missing {broken[2]}")
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run `fn(conn)` on the store thread. Internal: also used by sibling stores on the same database (BYOK
        secrets, and later cache and jobs), so every statement stays on the one connection."""
        if self._closed:
            raise RuntimeError("store is closed")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: fn(self._connect()))

    @staticmethod
    def _tx(conn: sqlite3.Connection, fn: Callable[[], T]) -> T:
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = fn()
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return out

    # -- MetadataStore ------------------------------------------------
    async def ensure_tenant(self, name: str) -> Tenant:
        def op(conn: sqlite3.Connection) -> Tenant:
            def body() -> Tenant:
                conn.execute(
                    "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?) ON CONFLICT(name) DO NOTHING",
                    (_new_id(), name, _now()),
                )
                row = conn.execute("SELECT id, name FROM tenants WHERE name = ?", (name,)).fetchone()
                return Tenant(id=row["id"], name=row["name"])

            return self._tx(conn, body)

        return await self.run(op)

    async def create_key(
        self, tenant_id: str, scope: str, limits_profile: str, key_hash: bytes, prefix: str, *, dev: bool = False
    ) -> ApiKey:
        key_id = _new_id()

        def op(conn: sqlite3.Connection) -> ApiKey:
            self._tx(
                conn,
                lambda: conn.execute(
                    "INSERT INTO api_keys (id, tenant_id, key_hash, prefix, scope, limits_profile, created_at, dev) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (key_id, tenant_id, bytes(key_hash), prefix, scope, limits_profile, _now(), int(dev)),
                ),
            )
            row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            return _key_from_row(row)

        return await self.run(op)

    async def find_key_by_hash(self, key_hash: bytes) -> tuple[ApiKey, Tenant] | None:
        key_hash = bytes(key_hash)
        now = time.monotonic()
        hit = self._keys.get(key_hash)
        if hit is not None and hit[0] > now:
            return hit[1]
        gen = self._keys_gen

        def op(conn: sqlite3.Connection) -> tuple[ApiKey, Tenant] | None:
            row = conn.execute(
                "SELECT k.*, t.name AS tenant_name FROM api_keys k JOIN tenants t ON t.id = k.tenant_id "
                "WHERE k.key_hash = ?",
                (key_hash,),
            ).fetchone()
            # The index lookup finds the candidate; the final equality check is constant-time.
            if row is None or not hmac.compare_digest(bytes(row["key_hash"]), key_hash):
                return None
            return _key_from_row(row), Tenant(id=row["tenant_id"], name=row["tenant_name"])

        found = await self.run(op)
        if found is None:
            self._keys.pop(key_hash, None)  # unknown keys are not cached
        elif gen == self._keys_gen:
            if len(self._keys) >= _KEY_CACHE_MAX:
                self._keys.clear()
            self._keys[key_hash] = (time.monotonic() + KEY_CACHE_S, found)
        return found

    async def mark_dev_key(self, key_id: str) -> None:
        """Mark a key as the one `epigram dev` made, so that no other profile accepts it."""
        await self.run(lambda conn: self._tx(
            conn, lambda: conn.execute("UPDATE api_keys SET dev = 1 WHERE id = ?", (key_id,))))
        self._forget_key(key_id)

    def _forget_key(self, key_id: str) -> None:
        self._keys_gen += 1
        for h in [h for h, (_, (k, _t)) in self._keys.items() if k.id == key_id]:
            del self._keys[h]

    async def list_keys(self, tenant_id: str | None = None) -> list[ApiKey]:
        def op(conn: sqlite3.Connection) -> list[ApiKey]:
            if tenant_id is None:
                rows = conn.execute("SELECT * FROM api_keys ORDER BY created_at, id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM api_keys WHERE tenant_id = ? ORDER BY created_at, id", (tenant_id,)
                ).fetchall()
            return [_key_from_row(r) for r in rows]

        return await self.run(op)

    async def revoke_key(self, key_id: str) -> bool:
        def op(conn: sqlite3.Connection) -> bool:
            cur = self._tx(
                conn,
                lambda: conn.execute(
                    "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (_now(), key_id)
                ),
            )
            return cur.rowcount == 1

        try:
            return await self.run(op)
        finally:
            self._forget_key(key_id)  # this process stops accepting the key at once (A23)

    async def add_usage(
        self,
        key_id: str,
        day: date,
        model: str,
        route: str,
        requests: int,
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        *,
        key_source: Literal["env", "tenant"] = "env",
        units: float = 0.0,
        cache_hits: int = 0,
        saved_usd: float = 0.0,
    ) -> None:
        if key_source not in ("env", "tenant"):
            raise ValueError(f"key_source must be 'env' or 'tenant'; got {key_source!r}")

        if self._closed:
            raise RuntimeError("store is closed")
        k = (key_id, day.isoformat(), model, route, key_source)
        with self._usage_lock:
            row = self._usage.get(k)
            if row is None:
                self._usage[k] = [int(requests), int(tokens_in), int(tokens_out), float(cost_usd), float(units),
                                  int(cache_hits), float(saved_usd)]
            else:
                row[0] += int(requests)
                row[1] += int(tokens_in)
                row[2] += int(tokens_out)
                row[3] += float(cost_usd)
                row[4] += float(units)
                row[5] += int(cache_hits)
                row[6] += float(saved_usd)
            if self._usage_timer is None:
                t = threading.Timer(USAGE_FLUSH_S, self._usage_due)
                t.daemon = True
                self._usage_timer = t
                t.start()

    def _usage_due(self) -> None:
        """Timer thread: hand the batch write to the store thread."""
        with self._usage_lock:
            self._usage_timer = None
        try:
            self._executor.submit(lambda: self._flush_usage(self._connect()))
        except RuntimeError:  # the store closed meanwhile; close() wrote the batch
            pass

    def _flush_usage(self, conn: sqlite3.Connection) -> None:
        """Store thread: write the usage batch in one transaction."""
        with self._usage_lock:
            if not self._usage:
                return
            batch, self._usage = self._usage, {}
        rows = [(*k, *v) for k, v in batch.items()]
        keyed = [r for r in rows if not r[0].startswith(PUBLIC_KEY_PREFIX)]
        public = [r for r in rows if r[0].startswith(PUBLIC_KEY_PREFIX)]

        def write() -> None:
            conn.executemany(_USAGE_UPSERT, keyed)
            conn.executemany(_PUBLIC_USAGE_UPSERT, public)

        try:
            self._tx(conn, write)
        except sqlite3.OperationalError:
            # Busy or locked past busy_timeout: keep the rows for the next write.
            with self._usage_lock:
                for k, v in batch.items():
                    cur = self._usage.get(k)
                    self._usage[k] = v if cur is None else [a + b for a, b in zip(cur, v, strict=True)]
                if self._usage_timer is None:
                    t = threading.Timer(USAGE_FLUSH_S, self._usage_due)
                    t.daemon = True
                    self._usage_timer = t
                    t.start()
            log.warning("usage rows not written yet (database busy); retrying in %d ms", int(USAGE_FLUSH_S * 1000))
        except Exception:
            log.exception("usage rows lost (%d); the event log still has the requests", len(rows))

    async def flush_usage(self) -> None:
        """Write the usage batch now."""
        await self.run(self._flush_usage)

    async def spend(self, key_id: str, since: date) -> float:
        def op(conn: sqlite3.Connection) -> float:
            self._flush_usage(conn)  # budgets see every recorded request
            table = "public_usage_daily" if key_id.startswith(PUBLIC_KEY_PREFIX) else "usage_daily"
            row = conn.execute(
                f"SELECT COALESCE(SUM(cost_usd), 0.0) FROM {table} WHERE key_id = ? AND day >= ?",  # table: one of two constants
                (key_id, since.isoformat()),
            ).fetchone()
            return float(row[0])

        return await self.run(op)

    async def usage(
        self, since: date, by: Literal["key", "tenant", "model", "route", "key_source", "day"]
    ) -> list[dict[str, Any]]:
        if by not in _USAGE_SQL:
            raise ValueError(f"usage(by=...) must be one of {', '.join(_USAGE_SQL)}; got {by!r}")
        sql = _USAGE_SQL[by].format(sums=_SUMS)

        def op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            self._flush_usage(conn)
            return [dict(r) for r in conn.execute(sql, (since.isoformat(),)).fetchall()]

        return await self.run(op)

    async def close(self) -> None:
        if self._closed:
            return

        with self._usage_lock:
            timer, self._usage_timer = self._usage_timer, None
        if timer is not None:
            timer.cancel()

        def op() -> None:
            with self._usage_lock:
                pending = bool(self._usage)
            if pending:
                self._flush_usage(self._connect())  # shutdown: write the batch before the connection closes
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, op)
        self._closed = True
        self._executor.shutdown(wait=True)
