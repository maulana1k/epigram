"""Data directory lock and tenant purge hooks.

Lock
----
One lock file, `<data_dir>/.lock`, locked **exclusively** with `flock(2)` by whichever process owns the data
directory:

- A server process (`epigram dev`, `epigram run`, an app under a test client) holds it for as long as it may write
  to the data directory. The event log has one writer, so a second server on the same data directory must not
  start: it fails at startup with `DataDirInUse` (F904) naming the holder. Take it at startup, before SQLite or
  the event log is opened, and release it after both are closed::

      from epigram.storage import data_dir
      from epigram.storage.lock import DataDirInUse, acquire_server

      try:
          lock = acquire_server(data_dir(config))   # never blocks
      except DataDirInUse as exc:                  # another server, or a purge: refuse to start (F904)
          ...
      ...
      lock.release()                               # at shutdown, after the store and the sink are closed

- `epigram purge` holds it (`acquire_exclusive`) for the whole run, so it never rewrites a segment a server is
  appending to, and a server never starts in the middle of a purge.

Read-only commands (`epigram logs`, `epigram costs`, `epigram keys list` and the like) take no lock: they read SQLite
(WAL) and closed or appended segments, which is safe while a server runs.

Both calls fail at once with `DataDirInUse` instead of waiting. The kernel drops the lock when the process
exits, so a crashed server or purge never leaves a stale lock behind. The holder writes one line into the lock
file, `<role> pid=<pid>` (`server` or `purge`), so a refused process can say who holds it; the file stays.
A `DataDirLock` is also a context manager. Locks are per open file: do not share a `DataDirLock` across a
`fork`.

Purge hooks
-----------
Stores that keep per-tenant rows (cache entries, jobs, webhook deliveries) register a hook so that
`epigram purge` deletes their rows without depending on them::

    async def purge_cache(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int: ...   # rows (to be) deleted
    register_purge_hook("cache_entries", purge_cache)

The name is the key in `epigram purge` output. Register at import time of a module inside the `epigram.storage`
package: `load_purge_hooks()` imports every module there before the purge runs. A hook runs offline, under the
exclusive lock, and with `dry_run=True` only counts. `secrets` (table `tenant_secrets`) is
registered here.
"""

from __future__ import annotations

import fcntl
import importlib
import os
import pkgutil
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Self

from epigram.diagnostics import Diagnostic

LOCK_FILE = ".lock"

PurgeHook = Callable[..., Awaitable[int]]  # (data_dir: Path, tenant_id: str, *, dry_run: bool) -> int


class DataDirInUse(Exception):
    """The data directory is locked by another process (a server, or a running purge)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.diagnostic = Diagnostic.of("F904", message)


class DataDirLock:
    """A held lock on `<data_dir>/.lock`. Release it once (later calls do nothing)."""

    def __init__(self, path: Path, fd: int, exclusive: bool):
        self.path = path
        self.exclusive = exclusive
        self._fd: int | None = fd

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _holder(path: Path) -> str:
    """The `<role> pid=<pid>` line the current holder wrote, or "" when unreadable."""
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()[:80]
    except OSError:
        return ""


def _acquire(data_dir: Path, role: str) -> DataDirLock:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / LOCK_FILE
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        holder = _holder(path)
        by = f" ({holder})" if holder else ""
        if holder.startswith("purge"):
            raise DataDirInUse(f"data directory {data_dir} is locked by a running `epigram purge`{by}; wait for it") from None
        if role == "server":
            raise DataDirInUse(
                f"data directory {data_dir} is already used by another epigram server{by}; the event log has one "
                "writer, so stop that server or give this one its own data directory ([storage] path)"
            ) from None
        raise DataDirInUse(f"data directory {data_dir} is in use by a running server{by}; stop it first") from None
    except BaseException:
        os.close(fd)
        raise
    try:  # best effort: tell a refused process who holds the lock
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{role} pid={os.getpid()}\n".encode("ascii"), 0)
    except OSError:
        pass
    return DataDirLock(path, fd, exclusive=True)


def acquire_server(data_dir: Path) -> DataDirLock:
    """Server side: exclusive lock, held for the server's lifetime. Raises `DataDirInUse` (F904) while another
    server or a purge holds the data directory."""
    return _acquire(data_dir, "server")


def acquire_exclusive(data_dir: Path) -> DataDirLock:
    """Purge side: exclusive lock. Raises `DataDirInUse` (F904) while a server (or another purge) holds it."""
    return _acquire(data_dir, "purge")


# ------------------------------------------------------------------ purge hooks

_HOOKS: dict[str, PurgeHook] = {}


def register_purge_hook(name: str, hook: PurgeHook) -> None:
    """Register `hook` under `name` (the output key). A second, different hook for one name is an error."""
    existing = _HOOKS.get(name)
    if existing is not None and existing is not hook:
        raise ValueError(f"purge hook {name!r} is already registered")
    _HOOKS[name] = hook


def load_purge_hooks() -> dict[str, PurgeHook]:
    """Import every module in `epigram.storage` (modules register their hooks at import), then return the hooks."""
    import epigram.storage as pkg

    for info in pkgutil.iter_modules(pkg.__path__):
        if not info.ispkg:
            importlib.import_module(f"{pkg.__name__}.{info.name}")
    return dict(sorted(_HOOKS.items()))


async def _purge_secrets(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
    """Stored provider keys (table `tenant_secrets`); 0 when the table does not exist yet."""
    from epigram.storage import DB_FILE

    path = Path(data_dir) / DB_FILE
    if not path.exists():
        return 0
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        found = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tenant_secrets'").fetchone()
        if found is None:
            return 0
        if dry_run:
            return int(conn.execute("SELECT COUNT(*) FROM tenant_secrets WHERE tenant_id = ?", (tenant_id,)).fetchone()[0])
        conn.execute("PRAGMA secure_delete = ON")  # overwrite freed pages: no ciphertext left in the file
        n = conn.execute("DELETE FROM tenant_secrets WHERE tenant_id = ?", (tenant_id,)).rowcount
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return int(n)
    finally:
        conn.close()


register_purge_hook("secrets", _purge_secrets)
