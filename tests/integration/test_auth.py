"""API keys, hashing, scopes (real SQLite under tmp_path)."""

from __future__ import annotations

import asyncio
import hashlib
import re

import pytest
from epigram.errors import HTTPError
from epigram.runtime.auth import (
    KEY_PREFIX,
    Principal,
    authenticate,
    create_key,
    generate_key,
    hash_key,
    key_prefix,
    require_scope,
)
from epigram.storage.sqlite import SqliteStore


def run(coro):
    return asyncio.run(coro)


def _status(exc: pytest.ExceptionInfo[HTTPError]) -> tuple[int, str]:
    return exc.value.status, exc.value.code


def test_generated_key_format():
    keys = {generate_key() for _ in range(200)}
    assert len(keys) == 200
    for k in keys:
        assert re.fullmatch(r"ep_[0-9A-Za-z]{40}", k), k
        assert k.startswith(KEY_PREFIX)
        assert key_prefix(k) == k[:10]
        assert hash_key(k) == hashlib.sha256(k.encode()).digest()


def test_authenticate_valid_key(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        raw, key = await create_key(store, "acme")
        assert key.prefix == key_prefix(raw) and key.scope == "api" and key.limits_profile == "default"
        p = await authenticate(store, f"Bearer {raw}")
        assert isinstance(p, Principal)
        assert p.key == key and p.tenant.name == "acme"
        # scheme is case-insensitive, surrounding whitespace tolerated
        assert (await authenticate(store, f"bearer   {raw} ")).key == key
        await store.close()

    run(go())


def test_missing_header_401(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        for header in (None, "", "Bearer", "Bearer "):
            with pytest.raises(HTTPError) as exc:
                await authenticate(store, header)
            assert _status(exc) == (401, "unauthorized")
        await store.close()

    run(go())


def test_wrong_scheme_401(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        raw, _ = await create_key(store, "acme")
        for header in (f"Basic {raw}", f"Token {raw}", raw):
            with pytest.raises(HTTPError) as exc:
                await authenticate(store, header)
            assert _status(exc) == (401, "unauthorized")
            assert raw not in exc.value.message
        await store.close()

    run(go())


def test_unknown_key_401(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        await create_key(store, "acme")
        with pytest.raises(HTTPError) as exc:
            await authenticate(store, f"Bearer {generate_key()}")
        assert _status(exc) == (401, "unauthorized")
        await store.close()

    run(go())


def test_revoked_key_401(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        raw, key = await create_key(store, "acme")
        await authenticate(store, f"Bearer {raw}")
        assert await store.revoke_key(key.id)
        with pytest.raises(HTTPError) as exc:
            await authenticate(store, f"Bearer {raw}")  # immediately, no cache
        assert _status(exc) == (401, "unauthorized")
        await store.close()

    run(go())


def test_admin_scope_satisfies_api(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        raw, key = await create_key(store, "ops", scope="admin", limits_profile="internal")
        assert (key.scope, key.limits_profile) == ("admin", "internal")
        p = await authenticate(store, f"Bearer {raw}")
        require_scope(p, "api")
        require_scope(p, "admin")
        with pytest.raises(ValueError):
            await create_key(store, "ops", scope="root")
        await store.close()

    run(go())


def test_api_scope_cannot_admin_403(tmp_path):
    async def go():
        store = SqliteStore(tmp_path / "m.db")
        raw, _ = await create_key(store, "acme")
        p = await authenticate(store, f"Bearer {raw}")
        require_scope(p, "api")
        with pytest.raises(HTTPError) as exc:
            require_scope(p, "admin")
        assert _status(exc) == (403, "forbidden")
        await store.close()

    run(go())
