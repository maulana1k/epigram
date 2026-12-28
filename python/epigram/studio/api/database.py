"""`GET /database` and `GET /database/rows`: epigram's own SQLite tables, read-only (decisions A48 and A51).

Three rules keep secrets and texts of users out of the page:

- **An allow list per table.** `SHOWN` names every column that may be read. Everything else is hidden, so a new table or
  column shows up as a name only until somebody lists it here. `HIDDEN` holds the reasons the page gives.
- **SQLite enforces it.** The connection that reads rows has an authorizer that refuses every column outside the list, so
  a hidden column cannot leak through a sort or a filter either.
- **No free SQL.** Table and column names come from the lists, values are bound, and the file is opened read-only with a
  time limit and a row limit.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.storage import db_path
from epigram.storage.sqlite import migrations
from epigram.studio.api._common import Endpoint, require_store

if TYPE_CHECKING:
    from epigram.app import Epigram

PAGE_ROWS = 50
TIME_LIMIT_S = 2.0  # one request; a table that needs longer shows no rows and says so
CELL_CHARS = 300
FILTER_CHARS = 200

_USAGE = ("key_id", "day", "model", "route", "key_source", "requests", "tokens_in", "tokens_out", "cost_usd", "units",
          "cache_hits", "saved_usd")
# What may leave the server, per table. Never add a column that holds a hash, a secret or text from a request.
SHOWN: dict[str, tuple[str, ...]] = {
    "schema_version": ("version",),
    "tenants": ("id", "name", "created_at"),
    "api_keys": ("id", "tenant_id", "prefix", "scope", "limits_profile", "created_at", "revoked_at", "dev"),
    "usage_daily": _USAGE,
    "public_usage_daily": _USAGE,
    "tenant_secrets": ("tenant_id", "provider", "master_key_id", "fingerprint", "created_at", "updated_at"),
    "cache_entries": ("scope", "size", "created_at", "expires_at", "last_used_at"),
    "jobs": ("id", "tenant_id", "key_id", "name", "state", "attempt", "webhook", "done", "total", "lease_owner",
             "lease_expires", "lease_s", "run_after", "created_at", "updated_at", "finished_at", "recoveries"),
    "webhook_deliveries": ("id", "job_id", "tenant_id", "webhook", "state", "attempts", "next_attempt", "created_at",
                           "updated_at", "finished_at"),
    "prompt_versions": ("name", "version", "sha256", "recorded_at"),
    "feedback": ("tenant_id", "request_id", "key_id", "score", "created_at", "updated_at"),
    "runs": ("id", "tenant_id", "key_id", "route", "model", "state", "reason", "tools", "steps", "max_steps", "cost_usd",
             "max_cost_usd", "created_at", "updated_at", "expires_at", "finished_at"),
    "run_calls": ("id", "run_id", "step", "position", "tool", "writes", "status", "decided_by", "decided_at",
                  "started_at", "finished_at"),
}
# The columns of the list, at most five and in this order: the rest of a row is in its detail. Without an entry: the first.
MAIN_COLUMNS = 5
MAIN: dict[str, tuple[str, ...]] = {
    "api_keys": ("prefix", "tenant_id", "scope", "limits_profile", "created_at"),
    "usage_daily": ("day", "route", "model", "requests", "cost_usd"),
    "public_usage_daily": ("day", "route", "model", "requests", "cost_usd"),
    "tenant_secrets": ("tenant_id", "provider", "fingerprint", "master_key_id", "updated_at"),
    "jobs": ("name", "state", "attempt", "tenant_id", "created_at"),
    "webhook_deliveries": ("webhook", "state", "attempts", "job_id", "created_at"),
    "feedback": ("request_id", "score", "tenant_id", "updated_at"),
    "runs": ("route", "state", "steps", "cost_usd", "created_at"),
    "run_calls": ("tool", "status", "writes", "decided_by", "started_at"),
}
_TEXT, _HASH, _SECRET = "Text of a user or a model", "A hash", "A secret"
HIDDEN: dict[str, dict[str, str]] = {
    "api_keys": {"key_hash": _HASH},
    "tenant_secrets": {"nonce": _SECRET, "ciphertext": _SECRET},
    "cache_entries": {"key": _HASH, "value": "A cached answer"},
    "jobs": {"payload": _TEXT, "payload_sha256": _HASH, "checkpoint": _TEXT, "error": "Can repeat text of a user",
             "idempotency_key": "Chosen by the client"},
    "webhook_deliveries": {"body": _TEXT, "last_error": "Can repeat a webhook address"},
    "feedback": {"label": _TEXT, "correction": _TEXT},
    "runs": {"history": _TEXT, "options": "Can hold a system prompt", "answer": _TEXT},
    "run_calls": {"model_id": "Written by the model", "arguments": _TEXT, "result": _TEXT},
}
NOT_LISTED = "Not listed in Studio, so it is hidden"
# Numbers that are a time in seconds since 1970; every other time in the database is ISO text.
EPOCH: dict[str, tuple[str, ...]] = {
    "cache_entries": ("created_at", "expires_at", "last_used_at"),
    "jobs": ("lease_expires", "run_after"),
    "webhook_deliveries": ("next_attempt",),
    "runs": ("expires_at",),
}
_TOTALS = frozenset({"sqlite_master", "dbstat"})


def routes(app: Epigram) -> list[Endpoint]:
    async def api_database(request: Request) -> Response:
        await require_store(app).flush_usage()  # usage is written in batches: the tables hold the latest numbers
        path = db_path(app.config)
        data = await asyncio.to_thread(_overview, path)
        return JSONResponse({"file": _shown_path(path, app.root), **data})

    async def api_rows(request: Request) -> Response:
        q = request.query_params
        try:
            page = max(0, int(q.get("page") or 0))
        except ValueError:
            raise HTTPError(422, "invalid_request", "page must be a number") from None
        if page > 10**9:
            raise HTTPError(422, "invalid_request", "page is too large")
        await require_store(app).flush_usage()
        return JSONResponse(await asyncio.to_thread(
            _rows, db_path(app.config), q.get("table") or "", page, q.get("sort") or None, q.get("desc") == "1",
            q.get("column") or None, (q.get("contains") or "")[:FILTER_CHARS]))

    return [
        Endpoint("GET", "/database", api_database),
        Endpoint("GET", "/database/rows", api_rows),
    ]


def _shown_path(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


@contextmanager
def _open(path: Path, allowed: Callable[[str, str], bool]) -> Iterator[sqlite3.Connection]:
    """A read-only connection that stops after `TIME_LIMIT_S` and reads only the columns `allowed(table, column)`."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=TIME_LIMIT_S)
    try:
        conn.execute("PRAGMA query_only = ON")
        until = time.monotonic() + TIME_LIMIT_S
        conn.set_progress_handler(lambda: time.monotonic() > until, 1000)

        def authorize(action: int, a: str | None, b: str | None, _db: str | None, _source: str | None) -> int:
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and a in ("table_info", "page_count", "page_size"):
                return sqlite3.SQLITE_OK
            # COUNT(*) reads a table without naming a column.
            if action == sqlite3.SQLITE_READ and (not b or allowed(a or "", b)):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        conn.set_authorizer(authorize)
        yield conn
    finally:
        conn.close()


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name")]


def _columns(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    """Every column by name and type. `hidden` says why the values of a column are not shown (null: they are), and `main`
    is its place in the list (null: only in the detail of a row)."""
    shown, why = SHOWN.get(table, ()), HIDDEN.get(table, {})
    main = [c for c in MAIN.get(table, shown) if c in shown][:MAIN_COLUMNS]
    return [{"name": name, "type": type_, "pk": bool(pk), "time": name in EPOCH.get(table, ()),
             "main": main.index(name) if name in main else None,
             "hidden": None if name in shown else why.get(name, NOT_LISTED)}
            for _cid, name, type_, _notnull, _default, pk in conn.execute(f"PRAGMA table_info({_quoted(table)})")]


def _try(conn: sqlite3.Connection, sql: str) -> list[Any] | None:
    try:
        return conn.execute(sql).fetchall()
    except sqlite3.OperationalError:  # out of time, or this SQLite has no `dbstat`
        return None


def _overview(path: Path) -> dict[str, Any]:
    with _open(path, lambda table, _column: table in _TOTALS) as conn:
        names = _tables(conn)
        tables = [{"name": name, "rows": None, "bytes": None, "columns": _columns(conn, name)} for name in names]
        for t in tables:
            count = _try(conn, f"SELECT COUNT(*) FROM {_quoted(t['name'])}")
            t["rows"] = count[0][0] if count else None
        sizes = dict(_try(conn, "SELECT m.tbl_name, SUM(s.pgsize) FROM dbstat s JOIN sqlite_master m ON m.name = s.name "
                                "GROUP BY m.tbl_name") or [])  # a table with its indexes
        # Not the size of the file: the latest pages can still be in the write-ahead log beside it.
        size = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
        for t in tables:
            t["bytes"] = sizes.get(t["name"])
    applied: set[int] = set()
    if "schema_version" in names:
        with _open(path, lambda table, column: (table, column) == ("schema_version", "version")) as conn:
            applied = {int(r[0]) for r in conn.execute("SELECT version FROM schema_version")}
    known = migrations()
    rows = [{"version": v, "name": name, "applied": v in applied} for v, name, _sql in known]
    rows += [{"version": v, "name": None, "applied": True} for v in sorted(applied - {v for v, _, _ in known})]
    return {"bytes": size, "tables": tables, "migrations": rows}


def _cell(value: Any) -> Any:
    if isinstance(value, bytes):
        return f"({len(value)} bytes)"
    if isinstance(value, str) and len(value) > CELL_CHARS:
        return value[:CELL_CHARS] + "\u2026"
    return value


def _rows(path: Path, table: str, page: int, sort: str | None, desc: bool, column: str | None,
          contains: str) -> dict[str, Any]:
    shown = SHOWN.get(table, ())
    # `rowid` gives the default order, newest first. SQLite names the column that stands for it, if there is one.
    with _open(path, lambda t, c: t == "sqlite_master" or (t == table and (c in shown or c == "ROWID"))) as conn:
        if table not in _tables(conn):
            raise HTTPError(404, "not_found", "no such table")
        columns = _columns(conn, table)
        cols = [c["name"] for c in columns if c["hidden"] is None]
        for name, what in ((sort, "sort"), (column, "filter")):
            if name is not None and name not in cols:
                raise HTTPError(422, "invalid_request", f"cannot {what} by this column")
        out: dict[str, Any] = {"table": table, "columns": columns, "page": page, "page_rows": PAGE_ROWS, "rows": [],
                               "more": False, "timed_out": False}
        if not cols:
            return out
        where, args = "", []
        if column is not None and contains:
            where, args = f" WHERE instr(lower(CAST({_quoted(column)} AS TEXT)), lower(?)) > 0", [contains]
        order = f"{_quoted(sort)} {'DESC' if desc else 'ASC'}, rowid DESC" if sort else "rowid DESC"
        sql = f"SELECT {', '.join(map(_quoted, cols))} FROM {_quoted(table)}{where} ORDER BY {order} LIMIT ? OFFSET ?"
        try:
            found = conn.execute(sql, [*args, PAGE_ROWS + 1, page * PAGE_ROWS]).fetchall()
        except sqlite3.OperationalError as exc:
            if "interrupted" not in str(exc) and "locked" not in str(exc):
                raise
            return {**out, "timed_out": True}
        out["rows"] = [[_cell(v) for v in row] for row in found[:PAGE_ROWS]]
        out["more"] = len(found) > PAGE_ROWS
        return out
