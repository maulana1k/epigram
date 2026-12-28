"""SQLite `FeedbackStore` (migration 0007, table `feedback`).

Runs on the metadata store's connection and thread (`SqliteStore.run`), like the cache and job stores, so closing the
metadata store closes it. Primary key `(tenant_id, request_id)`: a repeat post replaces score, label, correction and
key and keeps `created_at`. `epigram purge` runs the offline hook registered below (it opens the database file itself,
under the data directory lock) with `secure_delete` on, so no freed page keeps feedback text.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from epigram.feedback import FeedbackRecord, FeedbackStats
from epigram.storage.lock import register_purge_hook
from epigram.storage.sqlite import SqliteStore

_COLUMNS = "tenant_id, request_id, key_id, score, label, correction, created_at, updated_at"


def _row(r: tuple) -> FeedbackRecord:
    return FeedbackRecord(*r)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class SqliteFeedbackStore:
    def __init__(self, store: SqliteStore):
        self.store = store

    async def upsert(
        self, tenant_id: str, request_id: str, key_id: str, score: int, label: str | None, correction: str | None
    ) -> FeedbackRecord:
        now = _now()

        def op(conn: sqlite3.Connection) -> FeedbackRecord:
            def body() -> FeedbackRecord:
                conn.execute(
                    f"INSERT INTO feedback ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (tenant_id, request_id) DO UPDATE SET key_id = excluded.key_id, "
                    "score = excluded.score, label = excluded.label, correction = excluded.correction, "
                    "updated_at = excluded.updated_at",
                    (tenant_id, request_id, key_id, int(score), label, correction, now, now),
                )
                row = conn.execute(
                    f"SELECT {_COLUMNS} FROM feedback WHERE tenant_id = ? AND request_id = ?", (tenant_id, request_id)
                ).fetchone()
                return _row(row)

            return self.store._tx(conn, body)

        return await self.store.run(op)

    async def get(self, tenant_id: str, request_id: str) -> FeedbackRecord | None:
        def op(conn: sqlite3.Connection) -> FeedbackRecord | None:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM feedback WHERE tenant_id = ? AND request_id = ?", (tenant_id, request_id)
            ).fetchone()
            return None if row is None else _row(row)

        return await self.store.run(op)

    async def list(self, since: str | None = None) -> list[FeedbackRecord]:
        def op(conn: sqlite3.Connection) -> list[FeedbackRecord]:
            sql = f"SELECT {_COLUMNS} FROM feedback"
            args: tuple = ()
            if since is not None:
                sql += " WHERE updated_at >= ?"
                args = (since,)
            sql += " ORDER BY updated_at, tenant_id, request_id"
            return [_row(r) for r in conn.execute(sql, args)]

        return await self.store.run(op)

    async def stats(self, since: str | None = None) -> FeedbackStats:
        def op(conn: sqlite3.Connection) -> FeedbackStats:
            where, args = ("WHERE updated_at >= ?", (since,)) if since is not None else ("", ())
            by_score = {s: 0 for s in (-1, 0, 1)}
            for score, n in conn.execute(f"SELECT score, COUNT(*) FROM feedback {where} GROUP BY score", args):
                by_score[int(score)] = int(n)
            rows, mean, corrected = conn.execute(
                "SELECT COUNT(*), AVG(score), SUM(CASE WHEN correction IS NOT NULL AND correction != '' THEN 1 "
                f"ELSE 0 END) FROM feedback {where}",
                args,
            ).fetchone()
            return FeedbackStats(
                rows=int(rows),
                by_score=by_score,
                mean_score=None if mean is None else round(float(mean), 4),
                with_correction=int(corrected or 0),
            )

        return await self.store.run(op)

    async def purge_tenant(self, tenant_id: str) -> int:
        def op(conn: sqlite3.Connection) -> int:
            return int(
                self.store._tx(conn, lambda: conn.execute("DELETE FROM feedback WHERE tenant_id = ?", (tenant_id,)).rowcount)
            )

        return await self.store.run(op)


async def _purge_feedback(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
    """`epigram purge` hook: the tenant's feedback rows; 0 when the table does not exist yet."""
    from epigram.storage import DB_FILE

    path = Path(data_dir) / DB_FILE
    if not path.exists():
        return 0
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        found = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'feedback'").fetchone()
        if found is None:
            return 0
        if dry_run:
            return int(conn.execute("SELECT COUNT(*) FROM feedback WHERE tenant_id = ?", (tenant_id,)).fetchone()[0])
        conn.execute("PRAGMA secure_delete = ON")  # overwrite freed pages: no feedback text left in the file
        n = conn.execute("DELETE FROM feedback WHERE tenant_id = ?", (tenant_id,)).rowcount
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return int(n)
    finally:
        conn.close()


register_purge_hook("feedback", _purge_feedback)
