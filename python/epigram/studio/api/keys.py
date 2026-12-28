"""`/keys` and `/byok`: API keys, and the stored provider keys of tenants. Key hashes are never read."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.runtime.auth import SCOPES, create_key
from epigram.studio.api._common import Endpoint, require_store, tenant_names

if TYPE_CHECKING:
    from epigram.app import Epigram


def routes(app: Epigram) -> list[Endpoint]:
    async def api_keys_list(request: Request) -> Response:
        keys = await require_store(app).list_keys()
        names = await asyncio.to_thread(tenant_names, app.config)
        # The limits profiles defined in epigram.toml, so the create form offers a choice instead of free text.
        return JSONResponse({"keys": [_key_json(k, names) for k in keys], "limits_profiles": sorted(app.config.limits)})

    async def api_keys_create(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            raise HTTPError(422, "invalid_request", "body must be JSON") from None
        if not isinstance(body, dict):
            raise HTTPError(422, "invalid_request", "body must be a JSON object")
        tenant = str(body.get("tenant") or "").strip()
        scope = str(body.get("scope") or "api")
        limits = str(body.get("limits_profile") or "default")
        if not tenant:
            raise HTTPError(422, "invalid_request", "tenant is required")
        if scope not in SCOPES:
            raise HTTPError(422, "invalid_request", "scope must be api, admin or approve")
        if limits not in app.config.limits:
            raise HTTPError(422, "invalid_request",
                            f"unknown limits profile {limits!r}; defined: {', '.join(sorted(app.config.limits))}")
        raw, record = await create_key(require_store(app), tenant, scope, limits)
        names = await asyncio.to_thread(tenant_names, app.config)
        return JSONResponse({"key": raw, **_key_json(record, names)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    async def api_keys_revoke(request: Request) -> Response:
        key_id = request.path_params["key_id"]
        if not await require_store(app).revoke_key(key_id):
            raise HTTPError(404, "not_found", "no such key, or it is already revoked")
        return JSONResponse({"id": key_id, "revoked": True})

    async def api_byok(request: Request) -> Response:
        """Stored tenant provider keys (BYOK, plan 3.5): metadata and fingerprints only. Listing needs no master key,
        and nothing here decrypts a key."""
        from epigram.byok import SqliteSecretStore

        metas = await SqliteSecretStore(require_store(app), None).list()
        names = await asyncio.to_thread(tenant_names, app.config)
        uses = sorted(n for n, m in app.config.models.items() if m.key_source != "env")
        return JSONResponse({"models_using_tenant_keys": uses, "secrets": [
            {"tenant": names.get(m.tenant_id, m.tenant_id), "tenant_id": m.tenant_id, "provider": m.provider,
             "fingerprint": m.fingerprint, "master_key_id": m.master_key_id, "created_at": m.created_at.isoformat(),
             "updated_at": m.updated_at.isoformat()} for m in metas]})

    return [
        Endpoint("GET", "/keys", api_keys_list),
        Endpoint("POST", "/keys", api_keys_create),
        Endpoint("POST", "/keys/{key_id}/revoke", api_keys_revoke),
        Endpoint("GET", "/byok", api_byok),
    ]


def _key_json(k: Any, names: dict[str, str]) -> dict[str, Any]:
    """Public fields of a key. The hash is never read, so it cannot leak."""
    return {
        "id": k.id,
        "prefix": k.prefix,
        "tenant": names.get(k.tenant_id, k.tenant_id),
        "scope": k.scope,
        "limits_profile": k.limits_profile,
        "revoked": k.revoked_at is not None,
        "revoked_at": k.revoked_at.isoformat() if k.revoked_at else None,
    }
