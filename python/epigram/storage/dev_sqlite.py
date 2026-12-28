"""The file of the dev recorder (decision A46): `<data_dir>/dev-recorder.db`, a SQLite file of its own that anybody may
delete at any time. Only the dev profile writes it (`epigram.observe.dev_recorder`); Studio reads it.

The data is disposable, so nothing here is migrated or repaired: a file with another schema version, a damaged file, and
a file written under a looser ``log_prompts`` than the current one are deleted and started again. It cleans itself while it
is written: entries over `MAX_AGE_DAYS` (or ``log_retention_days``, when that is less) and, above `MAX_BYTES`, the oldest
entries go.

`epigram purge` deletes the whole file, for any tenant: a log line or an error need not name the tenant whose text it
quotes, so no selection of rows could promise that nothing of the tenant is left.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from epigram.storage.lock import register_purge_hook

DEV_FILE = "dev-recorder.db"
SCHEMA = 1
MAX_BYTES = 64 << 20
MAX_AGE_DAYS = 7
CLEAN_EVERY_S = 600.0  # how often a write looks for entries that are too old
SAME_ERROR = 50  # occurrences kept of one error; its group counts them all
MAX_LINKED = 200  # runs, jobs and nested requests that one timeline follows
MODES = ("off", "redacted", "full")

_SCHEMA_SQL = """
CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ts REAL NOT NULL,
  request_id TEXT, run_id TEXT, job_id TEXT, route TEXT,
  name TEXT NOT NULL, level INTEGER, fingerprint TEXT, data TEXT NOT NULL);
CREATE INDEX entries_kind ON entries (kind, id);
CREATE INDEX entries_request ON entries (request_id);
CREATE INDEX entries_run ON entries (run_id) WHERE run_id IS NOT NULL;
CREATE INDEX entries_fingerprint ON entries (fingerprint, id) WHERE fingerprint IS NOT NULL;
CREATE TABLE error_groups (
  fingerprint TEXT PRIMARY KEY, count INTEGER NOT NULL, first_ts REAL NOT NULL, last_ts REAL NOT NULL);
CREATE TABLE links (child TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, parent TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX links_parent ON links (parent);
"""


class Entry(NamedTuple):
    kind: str  # "model", "error", "log" or "cache"
    ts: float  # milliseconds since the epoch, like `ts` of the event log
    request_id: str | None
    run_id: str | None
    job_id: str | None
    route: str | None
    name: str  # the model, the type of the error, the logger, or the result of the cache
    level: int | None
    fingerprint: str | None
    data: str  # JSON


class Link(NamedTuple):
    child: str
    kind: str  # "run", "job" or "request": what `child` is
    name: str
    parent: str  # the request, run or job that started it
    ts: float


def _files(path: Path) -> list[Path]:
    return [path, *(path.with_name(path.name + end) for end in ("-wal", "-shm", "-journal"))]


def delete_file(path: Path) -> None:
    for p in _files(path):
        p.unlink(missing_ok=True)


class DevFile:
    """The writing side. One writer at a time; the caller sees to that."""

    def __init__(self, path: Path, mode: str, max_age_days: int = MAX_AGE_DAYS, max_bytes: int = MAX_BYTES):
        self.path, self.mode, self.max_age_days, self.max_bytes = path, mode, max_age_days, max_bytes
        self._conn: sqlite3.Connection | None = None
        self._inode = -1
        self._cleaned = 0.0

    def open(self) -> None:
        try:
            self._conn = self._connect()
        except sqlite3.DatabaseError:  # damaged, or not a database at all
            self.reset()
            return
        self.clean()

    def reset(self) -> None:
        """Throw everything away and start again."""
        self.close()
        delete_file(self.path)
        self._conn = self._connect()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Made before SQLite opens it, so that prompts are never in a file others can read. SQLite gives its -wal and
        # -shm files the mode of the database.
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            self._inode = os.fstat(fd).st_ino
        finally:
            os.close(fd)
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout = 2000")
            conn.execute("PRAGMA secure_delete = ON")
            if not self._usable(conn):
                conn.close()
                delete_file(self.path)
                return self._connect()
            conn.execute("PRAGMA synchronous = OFF")  # losing the last entries in a power cut is fine
            conn.execute("PRAGMA journal_size_limit = 4194304")
            return conn
        except BaseException:
            conn.close()
            raise

    def _usable(self, conn: sqlite3.Connection) -> bool:
        """Make the schema in a new file. False for a file of another version or of a looser `log_prompts`."""
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and not conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")  # only works before the first table
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(f"BEGIN; {_SCHEMA_SQL} PRAGMA user_version = {SCHEMA}; COMMIT;")
            conn.execute("INSERT INTO meta VALUES ('log_prompts', ?)", (self.mode,))
            return True
        if version != SCHEMA:
            return False
        stored = conn.execute("SELECT value FROM meta WHERE name = 'log_prompts'").fetchone()
        if stored is None or stored[0] not in MODES or MODES.index(stored[0]) > MODES.index(self.mode):
            return False
        conn.execute("UPDATE meta SET value = ? WHERE name = 'log_prompts'", (self.mode,))
        return True

    def write(self, entries: Sequence[Entry], links: Sequence[Link]) -> None:
        try:
            gone = os.stat(self.path).st_ino != self._inode
        except FileNotFoundError:
            gone = True
        if gone or self._conn is None:  # somebody deleted it: go on in a new one
            self.close()
            for p in _files(self.path)[1:]:
                p.unlink(missing_ok=True)
            self._conn = self._connect()
        conn = self._conn
        assert conn is not None
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany("INSERT OR IGNORE INTO links VALUES (?, ?, ?, ?, ?)", links)
            conn.executemany(
                "INSERT INTO entries (kind, ts, request_id, run_id, job_id, route, name, level, fingerprint, data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", entries)
            errors = [e for e in entries if e.fingerprint is not None]
            conn.executemany(
                "INSERT INTO error_groups VALUES (?, 1, ?, ?) ON CONFLICT (fingerprint) DO UPDATE SET "
                "count = count + 1, last_ts = max(last_ts, excluded.last_ts)",
                [(e.fingerprint, e.ts, e.ts) for e in errors])
            conn.executemany(
                "DELETE FROM entries WHERE fingerprint = ? AND id <= (SELECT id FROM entries WHERE fingerprint = ? "
                "ORDER BY id DESC LIMIT 1 OFFSET ?)",
                [(f, f, SAME_ERROR) for f in {e.fingerprint for e in errors}])
            conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        if time.monotonic() - self._cleaned > CLEAN_EVERY_S or self._size(conn) > self.max_bytes:
            self.clean()

    @staticmethod
    def _size(conn: sqlite3.Connection) -> int:
        """Bytes of the pages in use."""
        pages, free, size = (conn.execute(f"PRAGMA {p}").fetchone()[0] for p in ("page_count", "freelist_count", "page_size"))
        return int((pages - free) * size)

    def clean(self) -> None:
        conn = self._conn
        if conn is None:
            return
        self._cleaned = time.monotonic()
        n = 0
        if self.max_age_days > 0:
            n = conn.execute("DELETE FROM entries WHERE ts < ?", ((time.time() - self.max_age_days * 86400) * 1000,)).rowcount
        if self._size(conn) > self.max_bytes:
            while self._size(conn) > self.max_bytes * 0.8:  # room, so that not every write cleans
                some = max(1, conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0] // 10)
                last = conn.execute("DELETE FROM entries WHERE id IN (SELECT id FROM entries ORDER BY id LIMIT ?)", (some,)).rowcount
                n += last
                if last == 0:
                    break
        if n:
            conn.execute("DELETE FROM error_groups WHERE fingerprint NOT IN "
                         "(SELECT fingerprint FROM entries WHERE fingerprint IS NOT NULL)")
            conn.execute("DELETE FROM links WHERE ts < (SELECT COALESCE(MIN(ts), 9e18) FROM entries)")
            conn.execute("PRAGMA incremental_vacuum").fetchall()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()


# ------------------------------------------------------------------ reading


@contextlib.contextmanager
def _reading(path: Path) -> Iterator[sqlite3.Connection | None]:
    """A connection that cannot write, or None when there is no file to read."""
    if not path.exists():
        yield None
        return
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        yield None
        return
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 2000")
        yield conn
    finally:
        conn.close()


def _entry(row: sqlite3.Row) -> dict[str, Any]:
    out = {"id": row["id"], "kind": row["kind"], "ts": row["ts"], "request_id": row["request_id"],
           "run_id": row["run_id"], "job_id": row["job_id"], "route": row["route"], **json.loads(row["data"])}
    if row["fingerprint"] is not None:
        out["fingerprint"] = row["fingerprint"]
    return out


def _marks(n: int) -> str:
    return ", ".join("?" * n)


def find(path: Path, kind: str, *, after: int | None = None, before: int | None = None, limit: int = 100,
         **where: Any) -> list[dict[str, Any]]:
    """Entries of a kind, the newest first. `where` compares columns; `level` is the lowest one wanted, `request_id` is
    also the id of a run or a job, and `text` looks inside the entry."""
    parts, args = ["kind = ?"], [kind]
    for sql, value in (("id > ?", after), ("id < ?", before)):
        if value is not None:
            parts.append(sql)
            args.append(value)  # type: ignore[arg-type]
    for name, value in where.items():
        if value is None:
            continue
        if name == "request_id":
            parts.append("(request_id = ? OR run_id = ? OR job_id = ?)")
            args += [value] * 3
        elif name == "text":
            parts.append("instr(lower(data), lower(?)) > 0")
            args.append(json.dumps(value, ensure_ascii=False)[1:-1])
        else:
            parts.append(f"{name} {'>=' if name == 'level' else '='} ?")  # names come from this package
            args.append(value)
    with _reading(path) as conn:
        if conn is None:
            return []
        rows = conn.execute(f"SELECT * FROM entries WHERE {' AND '.join(parts)} ORDER BY id DESC LIMIT ?",
                            (*args, max(1, min(limit, 1000)))).fetchall()
    return [_entry(r) for r in rows]


def get(path: Path, kind: str, entry_id: int) -> dict[str, Any] | None:
    with _reading(path) as conn:
        row = conn and conn.execute("SELECT * FROM entries WHERE kind = ? AND id = ?", (kind, entry_id)).fetchone()
    return _entry(row) if row else None


def error_groups(path: Path, limit: int = 100) -> list[dict[str, Any]]:
    """One row per error, the latest first, with its last occurrence."""
    with _reading(path) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT e.*, g.count, g.first_ts, g.last_ts FROM error_groups g JOIN entries e ON e.id = "
            "(SELECT MAX(id) FROM entries WHERE fingerprint = g.fingerprint) ORDER BY e.id DESC LIMIT ?",
            (max(1, min(limit, 1000)),)).fetchall()
    return [_entry(r) | {"count": r["count"], "first_ts": r["first_ts"], "last_ts": r["last_ts"]} for r in rows]


def error(path: Path, ref: int | str) -> dict[str, Any] | None:
    """An error by the id of an occurrence, or the last occurrence by its fingerprint."""
    with _reading(path) as conn:
        if conn is None:
            return None
        row = conn.execute(f"SELECT * FROM entries WHERE kind = 'error' AND {'id' if isinstance(ref, int) else 'fingerprint'}"
                           " = ? ORDER BY id DESC LIMIT 1", (ref,)).fetchone()
        if row is None:
            return None
        group = conn.execute("SELECT count, first_ts, last_ts FROM error_groups WHERE fingerprint = ?",
                             (row["fingerprint"],)).fetchone()
        others = conn.execute("SELECT id, ts, request_id, run_id, job_id, route FROM entries WHERE fingerprint = ? "
                              "ORDER BY id DESC", (row["fingerprint"],)).fetchall()
    return _entry(row) | {**dict(group or {}), "occurrences": [dict(o) for o in others]}


def linked(path: Path, start: str) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """What started `start`, what it started (directly or not), and the entries of all of them, the oldest first."""
    with _reading(path) as conn:
        if conn is None:
            return None, [], []
        up = conn.execute("SELECT parent FROM links WHERE child = ?", (start,)).fetchone()
        ids, children, todo = {start}, [], [start]
        while todo and len(ids) < MAX_LINKED:
            rows = conn.execute(f"SELECT * FROM links WHERE parent IN ({_marks(len(todo))}) ORDER BY ts LIMIT ?",
                                (*todo, MAX_LINKED - len(ids))).fetchall()
            new = [r for r in rows if r["child"] not in ids]
            ids |= {r["child"] for r in new}
            children += [{"id": r["child"], "kind": r["kind"], "name": r["name"], "ts": r["ts"], "started_by": r["parent"]}
                         for r in new]
            todo = [r["child"] for r in new]
        entries = conn.execute(
            f"SELECT * FROM entries WHERE request_id IN ({_marks(len(ids))}) OR run_id = ? ORDER BY ts, id",
            (*ids, start)).fetchall()
    return (up["parent"] if up else None), children, [_entry(r) for r in entries]


def counts(path: Path) -> dict[str, int]:
    with _reading(path) as conn:
        return {} if conn is None else dict(conn.execute("SELECT kind, COUNT(*) FROM entries GROUP BY kind").fetchall())


def disk_bytes(path: Path) -> int:
    total = 0
    for p in _files(path):
        with contextlib.suppress(OSError):
            total += p.stat().st_size
    return total


async def _purge_dev(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
    """`epigram purge` hook: the whole file. The number is that of its entries; 1 for a file that cannot be read."""
    path = Path(data_dir) / DEV_FILE
    if not any(p.exists() for p in _files(path)):
        return 0
    try:
        n = sum(counts(path).values())
    except sqlite3.Error:
        n = 1
    if not dry_run:
        delete_file(path)
    return n


register_purge_hook("dev_recorder", _purge_dev)


def dump(value: dict[str, Any]) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    try:
        text.encode()
    except UnicodeEncodeError:  # half of a surrogate pair, which SQLite refuses
        text = json.dumps(value, separators=(",", ":"))
    return text
