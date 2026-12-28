"""`epigram keys create|list|revoke`."""

from __future__ import annotations

import argparse

from epigram.cli._common import EXIT_USAGE, CliError, emit, format_table, load, with_store
from epigram.storage import db_path


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("keys", parents=[common], help="create, list and revoke API keys")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{create,list,revoke}")
    c = cmds.add_parser("create", parents=[common], help="issue a key (shown once)")
    c.add_argument("--tenant", required=True, help="tenant name (created when missing)")
    c.add_argument("--scope", choices=("api", "admin", "approve"), default="api",
                   help="key scope (default: api); approve: only decides on tool calls that wait for approval")
    c.add_argument("--limits", default="default", metavar="P", help="[limits.<P>] profile (default: default)")
    c.set_defaults(func=run_create)
    ls = cmds.add_parser("list", parents=[common], help="list keys (never the plain key)")
    ls.add_argument("--tenant", help="only this tenant")
    ls.set_defaults(func=run_list)
    r = cmds.add_parser("revoke", parents=[common], help="revoke a key by its key id")
    r.add_argument("key_id")
    r.set_defaults(func=run_revoke)


def _tenant_names(config) -> dict[str, str]:
    path = db_path(config)
    if not path.exists():
        return {}
    import sqlite3

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return dict(conn.execute("SELECT id, name FROM tenants").fetchall())
    except sqlite3.OperationalError:  # file exists without the schema yet (for example made by `epigram doctor`)
        return {}
    finally:
        conn.close()


def run_create(args: argparse.Namespace) -> int:
    config = load(args)
    if args.limits not in config.limits:
        raise CliError(f"unknown limits profile {args.limits!r}; defined: {', '.join(sorted(config.limits))}", EXIT_USAGE)

    from epigram.runtime.auth import create_key

    async def go(store):
        return await create_key(store, args.tenant, args.scope, args.limits)

    raw, record = with_store(config, go)

    def human() -> None:
        print(f'Created key for tenant "{args.tenant}" (scope: {args.scope}, limits: {args.limits})')
        print(f"Key id: {record.id}")
        print(f"Key: {raw}")
        print("Store it now. It cannot be shown again.")

    # The plain key is in the output once, here, exactly as in the human output.
    data = {"key_id": record.id, "key": raw, "tenant": args.tenant, "scope": args.scope, "limits": args.limits}
    return emit(args, command="keys create", ok=True, data=data, human=human)


def run_list(args: argparse.Namespace) -> int:
    config = load(args)
    names = _tenant_names(config)

    async def go(store):
        return await store.list_keys()

    keys = with_store(config, go)
    if args.tenant:
        keys = [k for k in keys if names.get(k.tenant_id) == args.tenant]
    rows = [
        (k.id, k.prefix, names.get(k.tenant_id, k.tenant_id), k.scope, k.limits_profile,
         k.revoked_at.isoformat(timespec="seconds") if k.revoked_at else "-")
        for k in keys
    ]
    data = {
        "keys": [
            {"key_id": r[0], "prefix": r[1], "tenant": r[2], "scope": r[3], "limits": r[4],
             "revoked_at": None if r[5] == "-" else r[5]}
            for r in rows
        ]
    }
    headers = ["KEY ID", "PREFIX", "TENANT", "SCOPE", "LIMITS", "REVOKED"]
    return emit(args, command="keys list", ok=True, data=data, human=lambda: print(format_table(headers, rows)))


def run_revoke(args: argparse.Namespace) -> int:
    config = load(args)

    async def go(store):
        return await store.revoke_key(args.key_id)

    if not with_store(config, go):
        raise CliError(f"no active key with id {args.key_id!r} (see `epigram keys list`)")
    return emit(args, command="keys revoke", ok=True, data={"key_id": args.key_id},
                human=lambda: print(f"Revoked key {args.key_id}"))
