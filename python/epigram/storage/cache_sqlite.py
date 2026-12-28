"""SQLite `CacheStore` (migration 0003, table `cache_entries`).

Runs on the metadata store's connection and thread (`SqliteStore.run`), like the BYOK secret store, so it needs
no open or close of its own: closing the metadata store closes it. Rows: `(scope, key)` primary key, the encoded
`CachedResponse`, its size in bytes, and wall-clock `created_at`, `expires_at` and `last_used_at` (entries outlive
a restart).

- `get` returns None for a missing or expired row. A hit does not write: its use time is buffered in memory and
  written with the next `put` (least-recently-used order only matters when `put` evicts).
- `put` replaces the row, deletes expired rows, then evicts least-recently-used rows until the total size is at or
  below `max_bytes`. A value larger than `max_bytes` is not stored.
- `purge_tenant` deletes the tenant's scope. `epigram purge` runs the offline hook registered below instead (it opens
  the database file itself, under the data directory lock) with `secure_delete` on, so no freed page keeps text.
- `clear` and `remove` serve the Cache page of epigram Studio.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from epigram.runtime.cache import CachedResponse
from epigram.storage.lock import register_purge_hook
from epigram.storage.sqlite import SqliteStore

_EVICT_BATCH = 64
_MAX_TOUCHES = 4096  # buffered hit times kept between puts (older ones are dropped: only an LRU hint)


class SqliteCacheStore:
    def __init__(self, store: SqliteStore, max_bytes: int):
        self.store = store
        self.max_bytes = int(max_bytes)
        self._touched: dict[tuple[str, bytes], float] = {}
        self._total: int | None = None  # bytes stored; loaded on the first put (one server per data directory)

    async def get(self, scope: str, key: bytes) -> CachedResponse | None:
        now = time.time()

        def op(conn: sqlite3.Connection) -> bytes | None:
            row = conn.execute(
                "SELECT value FROM cache_entries WHERE scope = ? AND key = ? AND expires_at > ?", (scope, key, now)
            ).fetchone()
            return None if row is None else bytes(row[0])

        raw = await self.store.run(op)
        if raw is None:
            return None
        touched = self._touched
        if len(touched) < _MAX_TOUCHES or (scope, key) in touched:
            touched[(scope, key)] = now
        try:
            return CachedResponse.from_bytes(raw)
        except (ValueError, KeyError, TypeError):
            return None  # unreadable entry: a miss; the next put of this key replaces it

    async def expired(self, scope: str, key: bytes) -> bool:
        """Whether an entry is there that `get` no longer gives out. For the dev recorder: why a lookup missed."""
        sql = "SELECT 1 FROM cache_entries WHERE scope = ? AND key = ?"
        return await self.store.run(lambda conn: conn.execute(sql, (scope, key)).fetchone() is not None)

    async def put(self, scope: str, key: bytes, value: CachedResponse, ttl_s: float) -> None:
        raw = value.to_bytes()
        size = len(raw) + len(key) + len(scope.encode("utf-8"))
        if size > self.max_bytes or ttl_s <= 0:
            return
        now = time.time()
        touched, self._touched = self._touched, {}

        def op(conn: sqlite3.Connection) -> None:
            def body() -> None:
                if self._total is None:
                    self._total = int(conn.execute("SELECT COALESCE(SUM(size), 0) FROM cache_entries").fetchone()[0])
                if touched:
                    conn.executemany(
                        "UPDATE cache_entries SET last_used_at = ? WHERE scope = ? AND key = ? AND last_used_at < ?",
                        [(t, s, k, t) for (s, k), t in touched.items()],
                    )
                gone = conn.execute(
                    "SELECT COALESCE(SUM(size), 0), COUNT(*) FROM cache_entries WHERE expires_at <= ?", (now,)
                ).fetchone()
                if gone[1]:
                    conn.execute("DELETE FROM cache_entries WHERE expires_at <= ?", (now,))
                    self._total -= int(gone[0])
                old = conn.execute(
                    "SELECT size FROM cache_entries WHERE scope = ? AND key = ?", (scope, key)
                ).fetchone()
                if old is not None:
                    self._total -= int(old[0])
                conn.execute(
                    "INSERT OR REPLACE INTO cache_entries (scope, key, value, size, created_at, expires_at, "
                    "last_used_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (scope, key, raw, size, now, now + ttl_s, now),
                )
                self._total += size
                while self._total > self.max_bytes:
                    rows = conn.execute(
                        "SELECT scope, key, size FROM cache_entries WHERE NOT (scope = ? AND key = ?) "
                        "ORDER BY last_used_at, created_at LIMIT ?",
                        (scope, key, _EVICT_BATCH),
                    ).fetchall()
                    if not rows:
                        break
                    for s, k, n in rows:
                        if self._total <= self.max_bytes:
                            break
                        conn.execute("DELETE FROM cache_entries WHERE scope = ? AND key = ?", (s, k))
                        self._total -= int(n)

            try:
                self.store._tx(conn, body)
            except BaseException:
                self._total = None  # reload from the table next time
                raise

        await self.store.run(op)

    async def purge_tenant(self, tenant_id: str) -> int:
        def op(conn: sqlite3.Connection) -> int:
            n = self.store._tx(
                conn, lambda: conn.execute("DELETE FROM cache_entries WHERE scope = ?", (tenant_id,)).rowcount
            )
            self._total = None
            return int(n)

        self._touched = {k: v for k, v in self._touched.items() if k[0] != tenant_id}
        return await self.store.run(op)

    async def clear(self) -> int:
        """Delete every entry of every scope (epigram Studio). Returns how many there were."""
        def op(conn: sqlite3.Connection) -> int:
            n = self.store._tx(conn, lambda: conn.execute("DELETE FROM cache_entries").rowcount)
            self._total = 0
            return int(n)

        self._touched = {}
        return await self.store.run(op)

    async def remove(self, rowid: int, created_at: float) -> bool:
        """Delete one entry (epigram Studio). SQLite gives a free row number out again, so `created_at` must match too:
        a page that is out of date cannot delete another entry."""
        def op(conn: sqlite3.Connection) -> bool:
            n = self.store._tx(conn, lambda: conn.execute(
                "DELETE FROM cache_entries WHERE rowid = ? AND created_at = ?", (rowid, created_at)).rowcount)
            if n:
                self._total = None  # summed again on the next put
            return bool(n)

        return await self.store.run(op)


async def _purge_cache(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
    """`epigram purge` hook: the tenant's cache entries; 0 when the table does not exist yet."""
    from epigram.storage import DB_FILE

    path = Path(data_dir) / DB_FILE
    if not path.exists():
        return 0
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        found = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cache_entries'").fetchone()
        if found is None:
            return 0
        if dry_run:
            return int(conn.execute("SELECT COUNT(*) FROM cache_entries WHERE scope = ?", (tenant_id,)).fetchone()[0])
        conn.execute("PRAGMA secure_delete = ON")  # overwrite freed pages: no cached text left in the file
        n = conn.execute("DELETE FROM cache_entries WHERE scope = ?", (tenant_id,)).rowcount
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return int(n)
    finally:
        conn.close()


register_purge_hook("cache_entries", _purge_cache)
