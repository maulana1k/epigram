"""`epigram byok set|list|delete|rewrap`: per-tenant provider keys.

`set` reads the key from stdin (when piped) or a hidden prompt, never from an argument, so it does not land in shell
history. No command prints, logs or returns a key value; `list` shows fingerprints only.
"""

from __future__ import annotations

import argparse
import os
import sys

from epigram.cli._common import EXIT_USAGE, CliError, emit, format_table, load, read_stdin, with_store
from epigram.diagnostics import visible

LOST_KEY_NOTE = (
    "Keep the master key safe: if it is lost, every stored tenant key is unrecoverable and must be set again."
)


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser(
        "byok", parents=[common], help="per-tenant provider keys (encrypted at rest)",
        description="Store, list, delete and re-encrypt tenants' own provider keys. " + LOST_KEY_NOTE,
    )
    cmds = p.add_subparsers(dest="action", required=True, metavar="{set,list,delete,rewrap}")
    s = cmds.add_parser(
        "set", parents=[common], help="store a tenant's key (read from stdin or a hidden prompt)",
        description="Encrypt and store a tenant's provider key. The key is read from stdin when it is piped, "
        "otherwise from a hidden prompt; it is never accepted as an argument.",
    )
    s.add_argument("--tenant", required=True, help="tenant name or id (must exist; see `epigram keys create`)")
    s.add_argument("--provider", required=True, help="provider name as used in [models.*] provider")
    s.set_defaults(func=run_set)
    ls = cmds.add_parser("list", parents=[common], help="list stored keys (fingerprints only)")
    ls.add_argument("--tenant", help="only this tenant (name or id)")
    ls.set_defaults(func=run_list)
    d = cmds.add_parser("delete", parents=[common], help="delete a tenant's stored key")
    d.add_argument("--tenant", required=True, help="tenant name or id")
    d.add_argument("--provider", required=True, help="provider name")
    d.set_defaults(func=run_delete)
    r = cmds.add_parser(
        "rewrap", parents=[common], help="re-encrypt every stored key under the current master key",
        description="Re-encrypt stored keys that use a previous master key (from the previous-keys variable) under "
        "the current one. All or nothing. " + LOST_KEY_NOTE,
    )
    r.set_defaults(func=run_rewrap)


def _keyring(config):
    from epigram.byok import MasterKeyring

    return MasterKeyring.from_env(config.byok, os.environ)


async def _tenant(store, ref: str) -> tuple[str, str] | None:
    """(id, name) of the tenant whose id or name is `ref`."""

    def op(conn):
        row = conn.execute("SELECT id, name FROM tenants WHERE id = ? OR name = ? ORDER BY id = ? DESC LIMIT 1",
                           (ref, ref, ref)).fetchone()
        return (row["id"], row["name"]) if row is not None else None

    return await store.run(op)


def _read_key(prompt: str) -> str:
    if sys.stdin is None:
        raise CliError("no stdin to read the key from", EXIT_USAGE)
    if sys.stdin.isatty():
        import getpass

        text = getpass.getpass(prompt)
    else:
        text = read_stdin(strict=True)
    value = text.strip()
    if not value:
        raise CliError("no key given on stdin or at the prompt", EXIT_USAGE)
    if any(c.isspace() for c in value):
        raise CliError("the key must be a single token without spaces or line breaks", EXIT_USAGE)
    return value


def _meta_json(meta, name: str | None) -> dict:
    return {
        "tenant": name or meta.tenant_id,
        "tenant_id": meta.tenant_id,
        "provider": meta.provider,
        "fingerprint": meta.fingerprint,
        "master_key_id": meta.master_key_id,
        "created_at": meta.created_at.isoformat(timespec="seconds"),
        "updated_at": meta.updated_at.isoformat(timespec="seconds"),
    }


def _models_using(config, provider: str) -> list[str]:
    return sorted(n for n, m in config.models.items() if m.provider == provider and m.key_source != "env")


def run_set(args: argparse.Namespace) -> int:
    from epigram.byok import Secret, SqliteSecretStore

    config = load(args)
    keyring = _keyring(config)  # F108 / F113 before asking for the key

    async def find(store):
        return await _tenant(store, args.tenant)

    if with_store(config, find) is None:
        raise CliError(f"unknown tenant {args.tenant!r}; create it with `epigram keys create --tenant <name>`", EXIT_USAGE)
    secret = Secret(_read_key(f"{args.provider} key for tenant {args.tenant} (input hidden): "))

    async def go(store):
        tenant_id, name = await _tenant(store, args.tenant)
        meta = await SqliteSecretStore(store, keyring, 0).put(tenant_id, args.provider, secret)
        return meta, name

    try:
        meta, name = with_store(config, go)
    finally:
        keyring.wipe()
    used_by = _models_using(config, args.provider)

    def human() -> None:
        print(f'Stored the {meta.provider} key for tenant "{visible(name)}" ({meta.fingerprint}, master key {meta.master_key_id})')
        if not used_by:
            print(f"note: no model with provider {meta.provider!r} uses key_source \"tenant\" or \"tenant_or_env\"")

    data = {**_meta_json(meta, name), "used_by_models": used_by}
    return emit(args, command="byok set", ok=True, data=data, human=human)


def run_list(args: argparse.Namespace) -> int:
    from epigram.byok import SqliteSecretStore

    config = load(args)

    async def go(store):
        names = dict(await store.run(lambda conn: conn.execute("SELECT id, name FROM tenants").fetchall()))
        tenant_id = None
        if args.tenant:
            found = await _tenant(store, args.tenant)
            if found is None:
                return names, []
            tenant_id = found[0]
        return names, await SqliteSecretStore(store, None).list(tenant_id)

    names, metas = with_store(config, go)
    rows = [_meta_json(m, names.get(m.tenant_id)) for m in metas]

    def human() -> None:
        if not rows:
            print("No stored tenant keys.")
            return
        print(format_table(
            ["TENANT", "PROVIDER", "FINGERPRINT", "MASTER KEY", "CREATED", "ROTATED"],
            [(r["tenant"], r["provider"], r["fingerprint"], r["master_key_id"], r["created_at"], r["updated_at"])
             for r in rows],
        ))

    return emit(args, command="byok list", ok=True, data={"secrets": rows}, human=human)


def run_delete(args: argparse.Namespace) -> int:
    from epigram.byok import SqliteSecretStore

    config = load(args)

    async def go(store):
        found = await _tenant(store, args.tenant)
        if found is None:
            return None, False
        return found[1], await SqliteSecretStore(store, None).delete(found[0], args.provider)

    name, deleted = with_store(config, go)
    if name is None:
        raise CliError(f"unknown tenant {args.tenant!r}", EXIT_USAGE)
    if not deleted:
        raise CliError(f'no stored {args.provider} key for tenant "{name}"')

    def human() -> None:
        print(f'Deleted the {args.provider} key of tenant "{visible(name)}"')

    data = {"tenant": name, "provider": args.provider, "deleted": True}
    return emit(args, command="byok delete", ok=True, data=data, human=human)


def run_rewrap(args: argparse.Namespace) -> int:
    from epigram.byok import SqliteSecretStore

    config = load(args)
    keyring = _keyring(config)
    primary = keyring.primary_id

    async def go(store):
        return await SqliteSecretStore(store, keyring, 0).rewrap()

    try:
        count = with_store(config, go)
    finally:
        keyring.wipe()

    def human() -> None:
        print(f"Re-encrypted {count} stored key(s) under master key {primary}")

    return emit(args, command="byok rewrap", ok=True, data={"rewrapped": count, "master_key_id": primary}, human=human)
