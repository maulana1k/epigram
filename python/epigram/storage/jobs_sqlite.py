"""SQLite JobStore (migration ``0004_jobs.sql``).

Rows live in ``metadata.db`` next to keys and usage, and every statement runs on the metadata store's one thread and
connection (``SqliteStore.run``): the data directory has one writer (decision A20, ``storage/lock.py``).

Leases: ``lease`` picks the oldest runnable job (``queued`` and due, or ``running`` with an expired lease) whose name
has a free concurrency slot, marks it ``running`` with ``lease_expires = now + lease_s`` and counts the attempt, all in
one ``BEGIN IMMEDIATE`` transaction. ``checkpoint`` extends the lease. Because the server holds the data directory lock
exclusively, a ``running`` row found at startup belongs to a process that is gone: ``release_abandoned`` hands such
rows back to the queue at once instead of waiting for their leases to expire, and counts the recovery
(``recoveries``, migration 0005) so the runner can fail a job that keeps killing the process.

Idempotency: ``UNIQUE (tenant_id, name, idempotency_key)``. A second submit with the same key returns the existing job
when its payload is byte-identical (SHA-256), else raises `IdempotencyConflict` (HTTP 409 ``idempotency_conflict``).

Purge: the ``jobs`` and ``webhook_deliveries`` hooks delete a tenant's rows offline (``epigram purge``), with
``secure_delete`` on.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from epigram.jobs import TERMINAL_STATES, JobRecord, JobState
from epigram.storage.lock import register_purge_hook

if TYPE_CHECKING:  # pragma: no cover
    from epigram.storage.base import ApiKey, Tenant
    from epigram.storage.sqlite import SqliteStore

MAX_RETRY_BACKOFF_S = 60.0
_CANDIDATES = 256  # runnable rows looked at per lease


class IdempotencyConflict(Exception):
    """Same Idempotency-Key for the same tenant and job name, different payload."""

    def __init__(self, existing: JobRecord):
        super().__init__(f"Idempotency-Key already used for job {existing.id} with a different payload")
        self.existing = existing


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _record(row: sqlite3.Row) -> JobRecord:
    cp = row["checkpoint"]
    return JobRecord(
        id=row["id"],
        tenant_id=row["tenant_id"],
        key_id=row["key_id"],
        name=row["name"],
        state=row["state"],
        attempt=int(row["attempt"]),
        payload=bytes(row["payload"]),
        idempotency_key=row["idempotency_key"],
        webhook=row["webhook"],
        checkpoint=json.loads(cp) if cp else None,
        done=int(row["done"]),
        total=None if row["total"] is None else int(row["total"]),
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
        recoveries=int(row["recoveries"]),
    )


class SqliteJobStore:
    """`epigram.jobs.JobStore` on the metadata database.

    ``concurrency`` (job name to most running at once) is set by the runner: names not in it are never leased (a job
    whose file was removed stays queued). ``retry_backoff_s`` is the first retry delay; it doubles per attempt, capped
    at `MAX_RETRY_BACKOFF_S`."""

    def __init__(self, db: SqliteStore, *, concurrency: dict[str, int] | None = None, retry_backoff_s: float = 1.0):
        self.db = db
        self.concurrency = concurrency
        self.retry_backoff_s = retry_backoff_s

    @staticmethod
    def _tx(conn: sqlite3.Connection, fn: Any) -> Any:
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = fn()
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return out

    # -- JobStore --------------------------------------------------------------------------------------------------
    async def submit(
        self, tenant_id: str, key_id: str, name: str, payload: bytes, idempotency_key: str | None, webhook: str | None
    ) -> JobRecord:
        job_id = uuid.uuid4().hex
        payload = bytes(payload)
        digest = hashlib.sha256(payload).digest()

        def op(conn: sqlite3.Connection) -> JobRecord:
            now = _now_iso()
            try:
                self._tx(
                    conn,
                    lambda: conn.execute(
                        "INSERT INTO jobs (id, tenant_id, key_id, name, state, payload, payload_sha256, idempotency_key, "
                        "webhook, created_at, updated_at) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)",
                        (job_id, tenant_id, key_id, name, payload, digest, idempotency_key, webhook, now, now),
                    ),
                )
            except sqlite3.IntegrityError:
                if idempotency_key is None:
                    raise
                row = conn.execute(
                    "SELECT * FROM jobs WHERE tenant_id = ? AND name = ? AND idempotency_key = ?",
                    (tenant_id, name, idempotency_key),
                ).fetchone()
                if row is None:  # (another constraint failed)
                    raise
                existing = _record(row)
                if bytes(row["payload_sha256"]) != digest:
                    raise IdempotencyConflict(existing) from None
                return existing
            return _record(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

        return await self.db.run(op)

    async def lease(self, worker: str, lease_s: float) -> JobRecord | None:
        limits = self.concurrency

        def op(conn: sqlite3.Connection) -> JobRecord | None:
            def body() -> JobRecord | None:
                now = time.time()
                rows = conn.execute(
                    "SELECT id, name FROM jobs WHERE (state = 'queued' AND run_after <= ?) "
                    "OR (state = 'running' AND lease_expires < ?) ORDER BY created_at, id LIMIT ?",
                    (now, now, _CANDIDATES),
                ).fetchall()
                if not rows:
                    return None
                running = dict(
                    conn.execute(
                        "SELECT name, COUNT(*) FROM jobs WHERE state = 'running' AND lease_expires >= ? GROUP BY name",
                        (now,),
                    ).fetchall()
                )
                for row in rows:
                    name = row["name"]
                    if limits is not None and (name not in limits or running.get(name, 0) >= limits[name]):
                        continue
                    conn.execute(
                        "UPDATE jobs SET state = 'running', attempt = attempt + 1, lease_owner = ?, lease_expires = ?, "
                        "lease_s = ?, updated_at = ? WHERE id = ?",
                        (worker, now + lease_s, float(lease_s), _now_iso(), row["id"]),
                    )
                    return _record(conn.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone())
                return None

            return self._tx(conn, body)

        return await self.db.run(op)

    async def checkpoint(self, job_id: str, checkpoint: dict[str, Any] | None, done: int, total: int | None) -> None:
        data = None if checkpoint is None else json.dumps(checkpoint, separators=(",", ":"), allow_nan=False)

        def op(conn: sqlite3.Connection) -> None:
            self._tx(
                conn,
                lambda: conn.execute(
                    "UPDATE jobs SET checkpoint = COALESCE(?, checkpoint), done = ?, total = ?, updated_at = ?, "
                    "lease_expires = ? + COALESCE(lease_s, 0) WHERE id = ? AND state = 'running'",
                    (data, int(done), total, _now_iso(), time.time(), job_id),
                ),
            )

        await self.db.run(op)

    async def finish(self, job_id: str, state: JobState, error: str | None) -> None:
        if state not in ("queued", "running", *TERMINAL_STATES):
            raise ValueError(f"unknown job state {state!r}")
        backoff = self.retry_backoff_s

        def op(conn: sqlite3.Connection) -> None:
            def body() -> None:
                row = conn.execute("SELECT state, attempt FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if row is None or row["state"] in TERMINAL_STATES:
                    return
                now = time.time()
                attempt = int(row["attempt"])
                run_after = 0.0
                if state == "queued":
                    if error is None:  # handed back (drain): the attempt does not count
                        attempt = max(attempt - 1, 0)
                    else:  # retry after a backoff
                        run_after = now + min(MAX_RETRY_BACKOFF_S, backoff * (2 ** max(attempt - 1, 0)))
                finished = _now_iso() if state in TERMINAL_STATES else None
                conn.execute(
                    "UPDATE jobs SET state = ?, error = ?, attempt = ?, run_after = ?, lease_owner = NULL, "
                    "lease_expires = NULL, updated_at = ?, finished_at = ? WHERE id = ?",
                    (state, error, attempt, run_after, _now_iso(), finished, job_id),
                )

            self._tx(conn, body)

        await self.db.run(op)

    async def get(self, tenant_id: str, job_id: str) -> JobRecord | None:
        def op(conn: sqlite3.Connection) -> JobRecord | None:
            row = conn.execute("SELECT * FROM jobs WHERE id = ? AND tenant_id = ?", (job_id, tenant_id)).fetchone()
            return None if row is None else _record(row)

        return await self.db.run(op)

    async def purge_tenant(self, tenant_id: str) -> int:
        def op(conn: sqlite3.Connection) -> int:
            return int(self._tx(conn, lambda: conn.execute("DELETE FROM jobs WHERE tenant_id = ?", (tenant_id,))).rowcount)

        return await self.db.run(op)

    # -- runner helpers (SQLite only) ------------------------------------------------------------------------------
    async def release_abandoned(self) -> int:
        """Hand every ``running`` job back to the queue (attempt not counted, ``recoveries`` counted: the runner fails a
        job that keeps crashing the process). Call only at startup while holding the data directory lock: then no
        other process can be running them."""

        def op(conn: sqlite3.Connection) -> int:
            return int(
                self._tx(
                    conn,
                    lambda: conn.execute(
                        "UPDATE jobs SET state = 'queued', attempt = MAX(attempt - 1, 0), recoveries = recoveries + 1, "
                        "lease_owner = NULL, lease_expires = NULL, run_after = 0, updated_at = ? WHERE state = 'running'",
                        (_now_iso(),),
                    ),
                ).rowcount
            )

        return await self.db.run(op)

    async def prune_finished(self, keep_days: int) -> int:
        """Delete finished jobs older than ``keep_days`` (``[jobs] keep_finished_days``)."""
        cutoff = datetime.fromtimestamp(time.time() - keep_days * 86400, UTC).isoformat()

        def op(conn: sqlite3.Connection) -> int:
            return int(
                self._tx(
                    conn,
                    lambda: conn.execute(
                        "DELETE FROM jobs WHERE finished_at IS NOT NULL AND finished_at <= ?", (cutoff,)
                    ),
                ).rowcount
            )

        return await self.db.run(op)

    async def key_state(self, key_id: str) -> tuple[ApiKey, Tenant] | None:
        """The submitting key and its tenant (revoked keys included), or None when the key row is gone."""
        from epigram.storage.base import Tenant
        from epigram.storage.sqlite import _key_from_row

        def op(conn: sqlite3.Connection) -> Any:
            row = conn.execute(
                "SELECT k.*, t.name AS tenant_name FROM api_keys k JOIN tenants t ON t.id = k.tenant_id WHERE k.id = ?",
                (key_id,),
            ).fetchone()
            if row is None:
                return None
            return _key_from_row(row), Tenant(id=row["tenant_id"], name=row["tenant_name"])

        return await self.db.run(op)


async def _purge_jobs(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
    """Purge hook: a tenant's jobs, payloads and checkpoints included; 0 before migration 0004."""
    from epigram.storage import DB_FILE

    path = Path(data_dir) / DB_FILE
    if not path.exists():
        return 0
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        found = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'").fetchone()
        if found is None:
            return 0
        if dry_run:
            return int(conn.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id = ?", (tenant_id,)).fetchone()[0])
        conn.execute("PRAGMA secure_delete = ON")  # overwrite freed pages: no payload bytes left in the file
        n = conn.execute("DELETE FROM jobs WHERE tenant_id = ?", (tenant_id,)).rowcount
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return int(n)
    finally:
        conn.close()


async def _purge_webhook_deliveries(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
    """Purge hook: a tenant's webhook deliveries (``epigram.jobs.webhooks``); 0 before migration
    0005."""
    from epigram.storage import DB_FILE

    path = Path(data_dir) / DB_FILE
    if not path.exists():
        return 0
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'webhook_deliveries'"
        ).fetchone()
        if found is None:
            return 0
        if dry_run:
            sql = "SELECT COUNT(*) FROM webhook_deliveries WHERE tenant_id = ?"
            return int(conn.execute(sql, (tenant_id,)).fetchone()[0])
        conn.execute("PRAGMA secure_delete = ON")
        n = conn.execute("DELETE FROM webhook_deliveries WHERE tenant_id = ?", (tenant_id,)).rowcount
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return int(n)
    finally:
        conn.close()


register_purge_hook("jobs", _purge_jobs)
register_purge_hook("webhook_deliveries", _purge_webhook_deliveries)
