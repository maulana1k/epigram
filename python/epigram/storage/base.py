"""Storage protocols and row types (seam C2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal, Protocol, runtime_checkable


@dataclass(frozen=True)
class Tenant:
    id: str
    name: str


@dataclass(frozen=True)
class ApiKey:
    id: str
    tenant_id: str
    prefix: str
    scope: Literal["api", "admin", "approve"]  # approve: decides on tool calls that wait, nothing else
    limits_profile: str
    revoked_at: datetime | None
    dev: bool = False  # made by `epigram dev` for itself; only the dev profile accepts it


@dataclass(frozen=True)
class UsageRow:
    key_id: str
    day: date
    requests: int
    tokens_in: int
    tokens_out: int
    cost_usd: float


@runtime_checkable
class MetadataStore(Protocol):
    async def ensure_tenant(self, name: str) -> Tenant: ...

    async def create_key(
        self, tenant_id: str, scope: str, limits_profile: str, key_hash: bytes, prefix: str, *, dev: bool = False
    ) -> ApiKey: ...

    async def find_key_by_hash(self, key_hash: bytes) -> tuple[ApiKey, Tenant] | None: ...

    async def list_keys(self, tenant_id: str | None = None) -> list[ApiKey]: ...

    async def revoke_key(self, key_id: str) -> bool: ...

    async def add_usage(
        self,
        key_id: str,
        day: date,
        model: str,
        route: str,
        requests: int,
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        *,
        key_source: Literal["env", "tenant"] = "env",
        units: float = 0.0,
        cache_hits: int = 0,
        saved_usd: float = 0.0,
    ) -> None: ...

    async def spend(self, key_id: str, since: date) -> float: ...

    async def usage(
        self, since: date, by: Literal["key", "tenant", "model", "route", "key_source", "day"]
    ) -> list[dict[str, Any]]: ...

    async def close(self) -> None: ...


@runtime_checkable
class EventSink(Protocol):
    def write(self, record: dict[str, Any]) -> None:
        """Never raises; failures are counted (exposed in metrics)."""
        ...

    async def flush(self) -> None: ...

    async def close(self) -> None: ...
