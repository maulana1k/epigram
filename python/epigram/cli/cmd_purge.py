"""`epigram purge --tenant <id|name> [--dry-run] [--yes] [--json]`.

Offline: takes the data directory lock exclusively and refuses (F904) while a server holds it. Rewrites every
event segment without the tenant's records, runs the registered purge hooks (stored provider keys, and later
cache entries, jobs and webhook deliveries), and revokes the tenant's API keys (rows kept: they hold no personal
content). `usage_daily` rows are kept for billing. Re-running after an
interrupted purge is safe: each segment is replaced atomically.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Any

from epigram.cli._common import EXIT_USAGE, CliError, emit, load, run_async, wants_json
from epigram.diagnostics import visible


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("purge", parents=[common], help="delete a tenant's data (offline; stop the server first)")
    p.add_argument("--tenant", required=True, metavar="ID|NAME", help="tenant id or name")
    p.add_argument("--dry-run", action="store_true", help="print what would be deleted; change nothing")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation (required without a TTY)")
    p.set_defaults(func=run)


def _resolve_tenant(db: Path, ref: str) -> tuple[str, str]:
    if not db.exists():
        raise CliError(f"unknown tenant {ref!r}: no metadata database at {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT id, name FROM tenants WHERE id = ?", (ref,)).fetchone()
        row = row or conn.execute("SELECT id, name FROM tenants WHERE name = ?", (ref,)).fetchone()
    except sqlite3.OperationalError:
        row = None  # file without the schema yet
    finally:
        conn.close()
    if row is None:
        raise CliError(f"unknown tenant {ref!r} (see `epigram keys list`)")
    return str(row[0]), str(row[1])


def _confirm(args: argparse.Namespace, name: str, tenant_id: str) -> None:
    if args.dry_run or args.yes:
        return
    if wants_json(args) or not sys.stdin.isatty():
        raise CliError("epigram purge needs --yes when stdin is not a terminal (or with --json)", EXIT_USAGE)
    answer = input(f'Purge all data of tenant "{visible(name)}" ({tenant_id})? This cannot be undone. [y/N] ')
    if answer.strip().lower() not in ("y", "yes"):
        raise CliError("purge cancelled", EXIT_USAGE)


async def _metadata(config, tenant_id: str, dry_run: bool, data: Path) -> dict[str, Any]:
    """API keys revoked, usage rows kept, and every purge hook's count."""
    from epigram.storage import db_path
    from epigram.storage.lock import load_purge_hooks
    from epigram.storage.sqlite import SqliteStore

    store = SqliteStore(db_path(config))
    try:
        active = [k for k in await store.list_keys(tenant_id) if k.revoked_at is None]
        revoked = len(active)
        if not dry_run:
            revoked = sum([await store.revoke_key(k.id) for k in active])
    finally:
        await store.close()
    conn = sqlite3.connect(f"file:{db_path(config)}?mode=ro", uri=True)
    try:
        usage_kept = int(conn.execute(
            "SELECT COUNT(*) FROM usage_daily u JOIN api_keys k ON k.id = u.key_id WHERE k.tenant_id = ?",
            (tenant_id,),
        ).fetchone()[0])
    finally:
        conn.close()
    deleted = {name: int(await hook(data, tenant_id, dry_run=dry_run)) for name, hook in load_purge_hooks().items()}
    return {"keys_revoked": revoked, "usage_rows_kept": usage_kept, "deleted": deleted}


def run(args: argparse.Namespace) -> int:
    config = load(args)
    from epigram.diagnostics import Diagnostic
    from epigram.storage import data_dir, db_path, events_dir
    from epigram.storage.eventlog import purge_tenant_events
    from epigram.storage.lock import DataDirInUse, acquire_exclusive

    data = data_dir(config)
    try:
        lock = acquire_exclusive(data)
    except DataDirInUse as exc:
        err = CliError(str(exc))
        err.diagnostic = exc.diagnostic  # type: ignore[attr-defined]  (main renders it with --json)
        raise err from None
    with lock:
        tenant_id, name = _resolve_tenant(db_path(config), args.tenant)
        _confirm(args, name, tenant_id)
        events = purge_tenant_events(events_dir(config), tenant_id, dry_run=args.dry_run)
        meta = run_async(lambda: _metadata(config, tenant_id, args.dry_run, data))

    diagnostics = [Diagnostic.of("F903", f"corrupt event segment {seg} left unchanged") for seg in events.corrupt]
    diagnostics += [Diagnostic.of("F901", f"segment {seg}: {why}") for seg, why in events.failed]
    payload = {
        "tenant": {"id": tenant_id, "name": name},
        "dry_run": bool(args.dry_run),
        "records_removed": events.records_removed,
        "segments_rewritten": len(events.segments),
        "segments": [{"segment": s.segment, "records_removed": s.records_removed} for s in events.segments],
        **meta,
    }

    def human() -> None:
        verb = "Would remove" if args.dry_run else "Removed"
        head = "Dry run, nothing changed" if args.dry_run else "Purged"
        print(f'{head}: tenant "{visible(name)}" ({tenant_id})')
        print(f"  events: {verb.lower()} {events.records_removed} records in {len(events.segments)} segments")
        for s in events.segments:
            print(f"    {s.segment}  {s.records_removed}")
        for key, n in meta["deleted"].items():
            print(f"  {key}: {n} {'to delete' if args.dry_run else 'deleted'}")
        print(f"  api keys: {meta['keys_revoked']} {'to revoke' if args.dry_run else 'revoked'}")
        print(f"  usage_daily rows kept: {meta['usage_rows_kept']} (billing)")

    return emit(args, command="purge", ok=not events.failed, data=payload, diagnostics=diagnostics, human=human)
