"""The ``/jobs`` endpoints. ``/jobs`` is a reserved path.

| Endpoint | Answer |
|---|---|
| ``POST /jobs/{name}`` | 202 ``{"job_id", "state"}``. Body: the job's payload as JSON. Optional ``Idempotency-Key`` header (unique per tenant and job name: the same key with the same payload returns the existing job, with a different payload 409 ``idempotency_conflict``). Optional ``?webhook=<name>`` naming a ``[webhooks.<name>]`` entry (never a URL) |
| ``GET /jobs/{id}`` | 200 job status (below) |
| ``POST /jobs/{id}/cancel`` | 200 job status; a finished job is returned unchanged |

Every endpoint applies the policy pack of a plain route (decision A8): Content-Length check and body size limit,
auth with the ``api`` scope, the request bucket of the caller's limits profile, no ``system`` message in the payload
(decision R6), and the request timeout. Jobs are scoped to the caller's tenant: another tenant's job id answers 404
``not_found``. The status never contains the payload or the checkpoint::

    {"job_id", "name", "state", "attempt", "progress": {"done", "total"}, "error", "webhook",
     "created_at", "updated_at", "finished_at"}
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import anyio
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route

from epigram.errors import HTTPError
from epigram.runtime.guards import read_late, refuse_client_system
from epigram.runtime.pipeline import REQUEST_ID_HEADER, error_response, map_exception, new_request_id
from epigram.runtime.policy import RoutePolicy, deadline

if TYPE_CHECKING:  # pragma: no cover
    from epigram.app import Epigram
    from epigram.jobs import JobRecord
    from epigram.runtime.auth import Principal
    from epigram.runtime.pipeline import Pipeline

JOBS_PREFIX = "/jobs"
IDEMPOTENCY_HEADER = "idempotency-key"
MAX_IDEMPOTENCY_KEY = 255


def is_reserved(path: str) -> bool:
    return path == JOBS_PREFIX or path.startswith(JOBS_PREFIX + "/")


def status_body(record: JobRecord) -> dict[str, Any]:
    return {
        "job_id": record.id,
        "name": record.name,
        "state": record.state,
        "attempt": record.attempt,
        "progress": {"done": record.done, "total": record.total},
        "error": record.error,
        "webhook": record.webhook,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "finished_at": record.finished_at,
    }


def _not_found(what: str) -> HTTPError:
    return HTTPError(404, "not_found", what)


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for e in exc.errors(include_input=False, include_url=False):  # never echo the payload
        loc = ".".join(str(x) for x in e["loc"])
        parts.append(f"{loc}: {e['msg']}" if loc else str(e["msg"]))
    return "; ".join(parts) or "invalid job payload"


def routes(app: Epigram) -> list[BaseRoute]:
    async def guarded(request: Request, handler: Any, label: str) -> Response:
        rid = new_request_id()
        with app._recording(rid, label):
            return await respond(rid, request, handler, label)

    async def respond(rid: str, request: Request, handler: Any, label: str) -> Response:
        try:
            pipeline: Pipeline = app._require_pipeline()
            pol = RoutePolicy()
            dl = deadline(app.config.policy, pol, anyio.current_time())

            async def body() -> Response:
                pipeline._check_length(request)
                principal = await pipeline._auth(request)
                await pipeline.limiter.take_request(principal.key.id, principal.key.limits_profile)
                return await handler(request, pipeline, principal)

            if dl == math.inf:
                response = await body()
            else:
                response = None
                with anyio.CancelScope(deadline=dl):
                    response = await body()
                if response is None:
                    from epigram.runtime.pipeline import request_timeout_error

                    raise request_timeout_error(app.config.policy.request_timeout_s)
        except Exception as exc:  # noqa: BLE001  (mapped to the error contract)
            return error_response(map_exception(exc, label), rid)
        response.headers[REQUEST_ID_HEADER] = rid
        return response

    async def submit(request: Request, pipeline: Pipeline, principal: Principal) -> Response:
        from epigram.storage.jobs_sqlite import IdempotencyConflict

        name = request.path_params["name"]
        runner = app.jobs
        spec = app.job_specs.get(name)
        if spec is None:
            raise _not_found(f"no job named {name!r}")
        if runner is None:
            raise HTTPError(503, "upstream_unavailable", "the server is shutting down")
        webhook = request.query_params.get("webhook")
        if webhook is not None and webhook not in app.config.webhooks:
            configured = ", ".join(sorted(app.config.webhooks)) or "none"
            raise HTTPError(422, "invalid_request", f"unknown webhook {webhook!r}; configured webhooks: {configured}")
        idem = request.headers.get(IDEMPOTENCY_HEADER)
        if idem is not None:
            idem = idem.strip()
            if not idem or len(idem) > MAX_IDEMPOTENCY_KEY or not idem.isprintable():
                raise HTTPError(
                    422, "invalid_request", f"Idempotency-Key must be 1 to {MAX_IDEMPOTENCY_KEY} printable characters"
                )
        raw = await pipeline._read_body(request)
        try:
            value = read_late(spec.adapter.validate_json(raw or b""), spec.adapter)
        except ValidationError as exc:
            raise HTTPError(422, "invalid_request", _validation_message(exc)) from None
        refuse_client_system(value, spec.adapter)
        payload = spec.adapter.dump_json(value, warnings=False)  # a read `Iterable` is a list
        tenant_id = principal.tenant.id
        try:
            record = await runner.submit(tenant_id, principal.key.id, name, payload, idem, webhook)
        except IdempotencyConflict:
            raise HTTPError(
                409, "idempotency_conflict", "this Idempotency-Key was already used with a different payload"
            ) from None
        return JSONResponse({"job_id": record.id, "state": record.state}, status_code=202)

    async def get(request: Request, pipeline: Pipeline, principal: Principal) -> Response:
        job_id = request.path_params["job_id"]
        if app.job_store is None:
            raise _not_found(f"no job {job_id!r}")
        record = await app.job_store.get(principal.tenant.id, job_id)
        if record is None:
            raise _not_found(f"no job {job_id!r}")
        return JSONResponse(status_body(record))

    async def cancel(request: Request, pipeline: Pipeline, principal: Principal) -> Response:
        job_id = request.path_params["job_id"]
        record = None
        if app.jobs is not None:
            record = await app.jobs.cancel(principal.tenant.id, job_id)
        if record is None:
            raise _not_found(f"no job {job_id!r}")
        return JSONResponse(status_body(record))

    async def submit_ep(request: Request) -> Response:
        return await guarded(request, submit, "POST /jobs/{name}")

    async def get_ep(request: Request) -> Response:
        return await guarded(request, get, "GET /jobs/{id}")

    async def cancel_ep(request: Request) -> Response:
        return await guarded(request, cancel, "POST /jobs/{id}/cancel")

    return [
        Route(JOBS_PREFIX + "/{job_id}/cancel", cancel_ep, methods=["POST"]),
        Route(JOBS_PREFIX + "/{name}", submit_ep, methods=["POST"]),
        Route(JOBS_PREFIX + "/{job_id}", get_ep, methods=["GET"]),
    ]
