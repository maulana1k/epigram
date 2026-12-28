"""API keys, hashing and scopes.

Keys are shown once at creation and stored only as SHA-256 hashes. Lookup goes through the unique hash index; the
store then compares the stored hash with `hmac.compare_digest`. Raw keys never appear in errors or logs.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from typing import Literal

from epigram.errors import HTTPError
from epigram.storage.base import ApiKey, MetadataStore, Tenant

KEY_PREFIX = "ep_"
KEY_BODY_CHARS = 40
PREFIX_CHARS = 10
SCOPES = ("api", "admin", "approve")

_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_BODY_SPACE = 62**KEY_BODY_CHARS


def generate_key() -> str:
    """`ep_` + 40 base62 characters derived from 30 random bytes (about 238 bits kept)."""
    n = int.from_bytes(secrets.token_bytes(30), "big") % _BODY_SPACE
    chars = []
    for _ in range(KEY_BODY_CHARS):
        n, r = divmod(n, 62)
        chars.append(_BASE62[r])
    return KEY_PREFIX + "".join(reversed(chars))


def hash_key(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


def key_prefix(key: str) -> str:
    return key[:PREFIX_CHARS]


@dataclass(frozen=True)
class Principal:
    key: ApiKey
    tenant: Tenant


def _unauthorized(message: str) -> HTTPError:
    return HTTPError(401, "unauthorized", message, headers={"WWW-Authenticate": "Bearer"})


async def authenticate(store: MetadataStore, header: str | None, profile: str = "prod") -> Principal:
    """Resolve `Authorization: Bearer <key>`. Every failure is HTTP 401 `unauthorized`. The admin key that `epigram dev`
    makes for itself is refused unless `profile` is `dev`."""
    if not header or not header.strip():
        raise _unauthorized("missing API key")
    scheme, _, token = header.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer":
        raise _unauthorized("expected 'Authorization: Bearer <key>'")
    if not token:
        raise _unauthorized("missing API key")
    found = await store.find_key_by_hash(hash_key(token))
    if found is None:
        raise _unauthorized("invalid API key")
    key, tenant = found
    if key.revoked_at is not None:
        raise _unauthorized("API key revoked")
    if key.dev and profile != "dev":
        raise _unauthorized("this key was made by epigram dev and works only in the dev profile")
    return Principal(key=key, tenant=tenant)


def require_scope(p: Principal, scope: Literal["api", "admin", "approve"]) -> None:
    """`admin` keys pass every check; anything else missing is HTTP 403 `forbidden`."""
    if p.key.scope == scope or p.key.scope == "admin":
        return
    raise HTTPError(403, "forbidden", f"this API key lacks the '{scope}' scope")


async def create_key(
    store: MetadataStore, tenant: str, scope: str = "api", limits_profile: str = "default", *, dev: bool = False
) -> tuple[str, ApiKey]:
    """Create a key for `tenant` (created when missing). Returns the raw key (show it once) and its record."""
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}; got {scope!r}")
    t = await store.ensure_tenant(tenant)
    raw = generate_key()
    record = await store.create_key(t.id, scope, limits_profile, hash_key(raw), key_prefix(raw), dev=dev)
    return raw, record
