"""Per-tenant provider keys: BYOK (decision A3).

A tenant's provider key is encrypted at rest with AES-256-GCM (the ``cryptography`` package, optional extra
``epigram[byok]``, imported only when tenant keys are used; missing: F113). Every encryption uses a fresh random 96-bit
nonce. The associated data binds the tenant id and the provider name, so a ciphertext copied to another tenant or
provider row fails authentication instead of decrypting.

The master key comes from the env var named by ``[byok] master_key_env`` (default ``EPIGRAM_MASTER_KEY``): base64 of
exactly 32 bytes (missing or malformed: F108). Older master keys go in ``[byok] previous_keys_env`` (default
``EPIGRAM_MASTER_KEY_PREVIOUS``, comma-separated); they only decrypt. ``epigram byok rewrap`` re-encrypts every row under
the current master key. A row whose master key is not in the keyring, or whose authentication fails, is F902.

Security rules: a plaintext tenant key or master key is never logged, printed, returned in JSON, written to the event
log, or put in an exception message. ``Secret`` hides its value from ``repr``, ``str`` and pickling.

Limits of zeroization in Python (stated honestly): Python strings and bytes are immutable and may be copied by the
interpreter, so a plaintext key cannot be reliably wiped from memory. epigram keeps master keys in ``bytearray``
buffers that ``MasterKeyring.wipe()`` overwrites with zeros, keeps decrypted tenant keys only in ``Secret`` objects
(cached per process for ``[byok] cache_ttl_s`` seconds, dropped on ``put``, ``delete`` and ``rewrap``), and never
stores them on long-lived objects otherwise. Copies made by ``cryptography``, OpenSSL, ``httpx`` request headers and
the garbage collector are outside its control. Use a KMS-backed ``SecretStore`` if that matters for your threat model.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import secrets
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Protocol, runtime_checkable

from epigram.diagnostics import Diagnostic
from epigram.errors import EpigramError, HTTPError, UpstreamError

if TYPE_CHECKING:
    from epigram.config import ByokConfig, Config, ModelConfig, ProviderConfig
    from epigram.storage.sqlite import SqliteStore

__all__ = ["KeySource", "Secret", "SecretMeta", "SecretStore"]

KeySource = Literal["env", "tenant", "tenant_or_env"]

KEY_BYTES = 32  # AES-256
NONCE_BYTES = 12  # 96-bit GCM nonce, fresh per encryption
_AAD_PREFIX = b"epigram-byok/v1"
_KEY_ID_LABEL = b"epigram-byok-master-key-id"
_MASK = "****"
_GEN_HINT = 'generate one with: python -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())"'


class ByokError(EpigramError):
    """A BYOK failure with a diagnostic code (F108, F113, F902). The message never holds key material."""

    def __init__(self, code: str, message: str, *, hint: str | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.diagnostic = Diagnostic.of(code, message, hint=hint, severity="error")


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class Secret:
    """A provider key value. ``repr`` and ``str`` are ``Secret('****')``; pickling is refused."""

    _value: str = field(repr=False)

    def reveal(self) -> str:
        return self._value

    @property
    def fingerprint(self) -> str:
        """``"sha256:"`` plus the first 8 hex digits of the SHA-256 of the value (identifies, never reveals)."""
        return "sha256:" + hashlib.sha256(self._value.encode("utf-8")).hexdigest()[:8]

    def __repr__(self) -> str:
        return f"Secret('{_MASK}')"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("Secret values cannot be pickled")

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError("Secret values cannot be pickled")


@dataclass(frozen=True, slots=True)
class SecretMeta:
    tenant_id: str
    provider: str
    fingerprint: str
    master_key_id: str
    created_at: datetime
    updated_at: datetime


@runtime_checkable
class SecretStore(Protocol):
    """Seam C2/C4: a platform may back it with a KMS."""

    async def put(self, tenant_id: str, provider: str, value: Secret) -> SecretMeta: ...

    async def get(self, tenant_id: str, provider: str) -> Secret | None:
        """Raises ByokError F902 when the stored value cannot be decrypted."""
        ...

    async def delete(self, tenant_id: str, provider: str) -> bool: ...

    async def list(self, tenant_id: str | None = None) -> list[SecretMeta]: ...

    async def rewrap(self) -> int:
        """Re-encrypt rows under the current master key; returns the number of rows re-encrypted."""
        ...


# -- crypto ---------------------------------------------------------------
def _aesgcm() -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise ByokError(
            "F113", "tenant keys need the 'cryptography' package, which is not installed",
            hint="install it with `pip install epigram[byok]`",
        ) from exc
    return AESGCM


def _aad(tenant_id: str, provider: str) -> bytes:
    return b"\x00".join((_AAD_PREFIX, tenant_id.encode("utf-8"), provider.encode("utf-8")))


def master_key_id(key: bytes | bytearray) -> str:
    """Stable, non-reversible id of a master key (stored with each row to pick the decrypting key)."""
    return "mk-" + hashlib.sha256(_KEY_ID_LABEL + b"\x00" + bytes(key)).hexdigest()[:12]


def _decode_master_key(text: str, var: str, position: str = "") -> bytearray:
    where = f"{var}{position}"
    try:
        raw = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise ByokError("F108", f"{where} is not valid base64", hint=_GEN_HINT) from None
    if len(raw) != KEY_BYTES:
        raise ByokError("F108", f"{where} must decode to exactly {KEY_BYTES} bytes", hint=_GEN_HINT)
    return bytearray(raw)


class MasterKeyring:
    """The current master key (encrypts and decrypts) plus previous keys (decrypt only). Internal."""

    def __init__(self, primary: bytes | bytearray, previous: Sequence[bytes | bytearray] = ()):
        for k in (primary, *previous):
            if len(k) != KEY_BYTES:
                raise ByokError("F108", f"a master key must be exactly {KEY_BYTES} bytes", hint=_GEN_HINT)
        self._keys: dict[str, bytearray] = {master_key_id(primary): bytearray(primary)}
        for k in previous:
            self._keys.setdefault(master_key_id(k), bytearray(k))
        self.primary_id = next(iter(self._keys))

    @classmethod
    def from_env(cls, cfg: ByokConfig, env: Mapping[str, str]) -> MasterKeyring:
        _aesgcm()  # F113 before anything else when the extra is missing
        text = env.get(cfg.master_key_env, "")
        if not text.strip():
            raise ByokError(
                "F108", f"tenant keys are used but environment variable {cfg.master_key_env} is not set",
                hint="set it to a base64 32-byte key; " + _GEN_HINT,
            )
        primary = _decode_master_key(text, cfg.master_key_env)
        previous = [
            _decode_master_key(part, cfg.previous_keys_env, f" (entry {i})")
            for i, part in enumerate((p for p in env.get(cfg.previous_keys_env, "").split(",") if p.strip()), 1)
        ]
        return cls(primary, previous)

    @property
    def ids(self) -> list[str]:
        return list(self._keys)

    def encrypt(self, tenant_id: str, provider: str, value: Secret) -> tuple[str, bytes, bytes]:
        """(master_key_id, nonce, ciphertext) under the current master key with a fresh random nonce."""
        aead = _aesgcm()(bytes(self._keys[self.primary_id]))
        nonce = secrets.token_bytes(NONCE_BYTES)
        ct = aead.encrypt(nonce, value.reveal().encode("utf-8"), _aad(tenant_id, provider))
        return self.primary_id, nonce, ct

    def decrypt(self, key_id: str, tenant_id: str, provider: str, nonce: bytes, ciphertext: bytes) -> Secret:
        key = self._keys.get(key_id)
        if key is None:
            raise ByokError(
                "F902",
                f"the {provider} key of tenant {tenant_id} was encrypted with master key {key_id}, "
                "which is not in the keyring",
                hint="put the old master key in the previous-keys variable, then run `epigram byok rewrap`",
            )
        AESGCM = _aesgcm()
        from cryptography.exceptions import InvalidTag

        try:
            plain = AESGCM(bytes(key)).decrypt(bytes(nonce), bytes(ciphertext), _aad(tenant_id, provider))
        except InvalidTag:
            raise ByokError(
                "F902",
                f"the {provider} key of tenant {tenant_id} failed authentication "
                "(wrong master key, or the row was moved or changed)",
                hint="set it again with `epigram byok set`",
            ) from None
        return Secret(plain.decode("utf-8"))

    def wipe(self) -> None:
        """Overwrite the master key buffers with zeros (see the module docstring for the limits)."""
        for k in self._keys.values():
            k[:] = bytes(len(k))
        self._keys.clear()

    def __repr__(self) -> str:
        return f"MasterKeyring(primary={self.primary_id!r}, keys={len(self._keys)})"


# -- SQLite store ---------------------------------------------------------
def _now() -> str:
    return datetime.now(UTC).isoformat()


def _meta(row: sqlite3.Row) -> SecretMeta:
    return SecretMeta(
        tenant_id=row["tenant_id"],
        provider=row["provider"],
        fingerprint=row["fingerprint"],
        master_key_id=row["master_key_id"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _no_keyring() -> NoReturn:
    raise ByokError("F108", "no master key is loaded, so tenant keys cannot be encrypted or decrypted",
                    hint="set the master key environment variable ([byok] master_key_env)")


class SqliteSecretStore:
    """``SecretStore`` on the metadata database (table ``tenant_secrets``, migration 0002).

    ``keyring`` may be None for metadata-only use (``list``, ``delete``); ``put``, ``get`` and ``rewrap`` then raise
    F108. Decrypted keys are cached per process for ``cache_ttl_s`` seconds (0 turns the cache off).
    """

    def __init__(self, store: SqliteStore, keyring: MasterKeyring | None, cache_ttl_s: float = 60.0):
        self.store = store
        self.keyring = keyring
        self.cache_ttl_s = cache_ttl_s
        self._cache: dict[tuple[str, str], tuple[float, Secret | None]] = {}

    def _keys(self) -> MasterKeyring:
        if self.keyring is None:
            _no_keyring()
        return self.keyring

    def _forget(self, tenant_id: str | None = None, provider: str | None = None) -> None:
        if tenant_id is None:
            self._cache.clear()
        else:
            self._cache.pop((tenant_id, provider or ""), None)

    async def put(self, tenant_id: str, provider: str, value: Secret) -> SecretMeta:
        if not tenant_id or not provider:
            raise ValueError("tenant_id and provider must not be empty")
        if not value.reveal():
            raise ValueError("the key value must not be empty")
        key_id, nonce, ct = self._keys().encrypt(tenant_id, provider, value)
        fp = value.fingerprint
        now = _now()

        def op(conn: sqlite3.Connection) -> SecretMeta:
            def body() -> SecretMeta:
                conn.execute(
                    "INSERT INTO tenant_secrets (tenant_id, provider, master_key_id, nonce, ciphertext, fingerprint, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (tenant_id, provider) DO UPDATE SET master_key_id = excluded.master_key_id, "
                    "nonce = excluded.nonce, ciphertext = excluded.ciphertext, fingerprint = excluded.fingerprint, "
                    "updated_at = excluded.updated_at",
                    (tenant_id, provider, key_id, nonce, ct, fp, now, now),
                )
                row = conn.execute(
                    "SELECT * FROM tenant_secrets WHERE tenant_id = ? AND provider = ?", (tenant_id, provider)
                ).fetchone()
                return _meta(row)

            return self.store._tx(conn, body)

        meta = await self.store.run(op)
        self._forget(tenant_id, provider)
        return meta

    async def get(self, tenant_id: str, provider: str) -> Secret | None:
        ck = (tenant_id, provider)
        hit = self._cache.get(ck)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        keyring = self._keys()

        def op(conn: sqlite3.Connection) -> tuple[Any, ...] | None:
            row = conn.execute(
                "SELECT master_key_id, nonce, ciphertext FROM tenant_secrets WHERE tenant_id = ? AND provider = ?",
                (tenant_id, provider),
            ).fetchone()
            return tuple(row) if row is not None else None

        row = await self.store.run(op)
        value = keyring.decrypt(row[0], tenant_id, provider, row[1], row[2]) if row is not None else None
        if self.cache_ttl_s > 0:
            self._cache[ck] = (time.monotonic() + self.cache_ttl_s, value)
        return value

    async def delete(self, tenant_id: str, provider: str) -> bool:
        def op(conn: sqlite3.Connection) -> bool:
            cur = self.store._tx(
                conn,
                lambda: conn.execute(
                    "DELETE FROM tenant_secrets WHERE tenant_id = ? AND provider = ?", (tenant_id, provider)
                ),
            )
            return cur.rowcount == 1

        out = await self.store.run(op)
        self._forget(tenant_id, provider)
        return out

    async def list(self, tenant_id: str | None = None) -> list[SecretMeta]:
        cols = "tenant_id, provider, fingerprint, master_key_id, created_at, updated_at"

        def op(conn: sqlite3.Connection) -> list[SecretMeta]:
            if tenant_id is None:
                rows = conn.execute(f"SELECT {cols} FROM tenant_secrets ORDER BY tenant_id, provider").fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {cols} FROM tenant_secrets WHERE tenant_id = ? ORDER BY provider", (tenant_id,)
                ).fetchall()
            return [_meta(r) for r in rows]

        return await self.store.run(op)

    async def rewrap(self) -> int:
        """Re-encrypt every row not under the current master key, in one transaction (all or nothing: F902 on the
        first row that cannot be decrypted, and nothing changes)."""
        keyring = self._keys()

        def op(conn: sqlite3.Connection) -> int:
            def body() -> int:
                rows = conn.execute(
                    "SELECT tenant_id, provider, master_key_id, nonce, ciphertext FROM tenant_secrets "
                    "WHERE master_key_id != ?",
                    (keyring.primary_id,),
                ).fetchall()
                now = _now()
                for r in rows:
                    value = keyring.decrypt(r["master_key_id"], r["tenant_id"], r["provider"], r["nonce"],
                                            r["ciphertext"])
                    key_id, nonce, ct = keyring.encrypt(r["tenant_id"], r["provider"], value)
                    del value
                    conn.execute(
                        "UPDATE tenant_secrets SET master_key_id = ?, nonce = ?, ciphertext = ?, updated_at = ? "
                        "WHERE tenant_id = ? AND provider = ?",
                        (key_id, nonce, ct, now, r["tenant_id"], r["provider"]),
                    )
                return len(rows)

            return self.store._tx(conn, body)

        n = await self.store.run(op)
        self._forget()
        return n


# -- key resolution ---------------------------------------------------------
def provider_key_missing(provider: str, source: str) -> HTTPError:
    return HTTPError(
        403,
        "provider_key_missing",
        f"no {provider} key is stored for this tenant (key_source = \"{source}\")",
    )


def _env_key(provider: ProviderConfig, env: Mapping[str, str]) -> Secret | None:
    if not provider.api_key_env:
        return None
    value = env.get(provider.api_key_env)
    return Secret(value) if value else None


async def resolve_key(
    model: ModelConfig,
    provider: ProviderConfig,
    tenant_id: str | None,
    store: SecretStore | None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Secret, Literal["env", "tenant"]]:
    """The provider key for one model call and where it came from.

    ``"env"``: the app key from ``providers.<p>.api_key_env`` (an empty Secret when the provider has no key env).
    ``"tenant"``: the tenant's stored key; missing (or no tenant) raises HTTPError 403 ``provider_key_missing`` and
    never falls back to the app key. ``"tenant_or_env"``: the tenant's key when stored, else the app key.
    """
    env = os.environ if env is None else env
    source = model.key_source
    if source != "env":
        if tenant_id and store is not None:
            found = await store.get(tenant_id, model.provider)
            if found is not None:
                return found, "tenant"
        if source == "tenant":
            raise provider_key_missing(model.provider, source)
    app = _env_key(provider, env)
    if app is not None:
        return app, "env"
    if provider.api_key_env:
        if source == "tenant_or_env":
            raise provider_key_missing(model.provider, source)
        raise UpstreamError(f"environment variable {provider.api_key_env} is not set", retryable=False)
    return Secret(""), "env"


def uses_tenant_keys(config: Config) -> list[str]:
    """Names of models whose ``key_source`` is not ``"env"``."""
    return [n for n, m in config.models.items() if m.key_source != "env"]


def open_secret_store(config: Config, store: SqliteStore, env: Mapping[str, str] | None = None) -> SqliteSecretStore | None:
    """Startup helper: None when no model uses tenant keys; else a store with the keyring loaded from the env
    (ByokError F108 or F113 when that fails, so startup can stop with the code)."""
    if not uses_tenant_keys(config):
        return None
    keyring = MasterKeyring.from_env(config.byok, os.environ if env is None else env)
    return SqliteSecretStore(store, keyring, config.byok.cache_ttl_s)


def redact(text: str, *values: Secret | None) -> str:
    """Replace every occurrence of each non-empty secret value in ``text`` with ``****``."""
    for v in values:
        if v is not None and v.reveal():
            text = text.replace(v.reveal(), _MASK)
    return text
