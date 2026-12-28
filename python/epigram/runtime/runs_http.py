"""The ``/runs`` endpoints (decision A38). ``/runs`` is a reserved path.

| Endpoint | Scope | Answer |
|---|---|---|
| ``GET /runs/{id}`` | ``api`` or ``approve`` | 200 the run: state, answer, and the calls that wait with their arguments |
| ``POST /runs/{id}/approve`` | ``approve`` | 200 the run. Body ``{"call_id": "...", "status": "waiting"}`` |
| ``POST /runs/{id}/reject`` | ``approve`` | the same |

An ``admin`` key passes every check, but the key that started a run never decides on it: 403 ``forbidden``. A call that is
decided already, whose time is over, or whose status is not the ``status`` of the body (``waiting`` or ``unknown``, what
the person saw) is 409 ``run_conflict``, and nothing runs. Runs belong to a tenant: another tenant's id is 404.
The history of the run, which holds what tools returned, is never part of an answer. Once a run is over, its ``text`` is
what ``[storage] log_prompts`` leaves of it (decision A39); with ``off`` that is the answer in `RunHost.held` or null.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

import anyio
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route

from epigram.errors import HTTPError
from epigram.runtime.auth import authenticate
from epigram.runtime.pipeline import (
    REQUEST_ID_HEADER,
    error_response,
    map_exception,
    new_request_id,
    request_timeout_error,
)
from epigram.runtime.policy import RoutePolicy, deadline
from epigram.runtime.runs import open_calls
from epigram.storage.runs_sqlite import Refused

if TYPE_CHECKING:  # pragma: no cover
    from epigram.app import Epigram
    from epigram.runtime.runs import RunHost
    from epigram.storage.base import ApiKey

RUNS_PREFIX = "/runs"

_REFUSED = {
    "not_found": (404, "not_found", "no such call in this run"),
    "own_run": (403, "forbidden", "the key that started a run cannot decide on its calls"),
    "not_waiting": (409, "run_conflict", "this call does not wait for a decision"),
    "changed": (409, "run_conflict", "the status of this call has changed; this decision was not saved"),
    "expired": (409, "run_conflict", "the time to decide on this call is over; the tool did not run"),
}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: str
    status: Literal["waiting", "unknown"]  # what the person saw


def is_reserved(path: str) -> bool:
    return path == RUNS_PREFIX or path.startswith(RUNS_PREFIX + "/")


async def run_body(host: RunHost, tenant_id: str | None, run_id: str) -> dict[str, Any]:
    calls = await host.store.calls(run_id)  # before the run: the arguments of a run that is open then were not wiped
    record = await host.store.get(tenant_id, run_id)
    if record is None:
        raise HTTPError(404, "not_found", f"no run {run_id!r}")
    text = host.held(run_id) if record.answer is None and record.state == "completed" else record.answer
    return {
        "run_id": record.id, "state": record.state, "reason": record.reason, "text": text,
        "calls": open_calls(record.state, calls), "steps": record.steps, "cost_usd": record.cost_usd,
        "created_at": record.created_at, "updated_at": record.updated_at, "finished_at": record.finished_at,
    }


async def decide(host: RunHost, tenant_id: str | None, run_id: str, decision: Decision, approve: bool,
                 by: str) -> dict[str, Any]:
    """Answer a call and continue the run after the last answer. Also used by Studio (`by` "studio", no tenant)."""
    try:
        if await host.store.decide(tenant_id, run_id, decision.call_id, approve, status=decision.status, by=by):
            host.resume(run_id)
    except Refused as exc:
        raise HTTPError(*_REFUSED[exc.why]) from None
    return await run_body(host, tenant_id, run_id)


def routes(app: Epigram) -> list[BaseRoute]:
    async def guarded(request: Request, label: str, handler: Any) -> Response:
        rid = new_request_id()
        with app._recording(rid, label):
            return await respond(rid, request, label, handler)

    async def respond(rid: str, request: Request, label: str, handler: Any) -> Response:
        try:
            pipeline = app._require_pipeline()
            body = None
            with anyio.CancelScope(deadline=deadline(app.config.policy, RoutePolicy(), anyio.current_time())):
                pipeline._check_length(request)
                p = await authenticate(pipeline.store, request.headers.get("authorization"), app.config.profile)
                await pipeline.limiter.take_request(p.key.id, p.key.limits_profile)
                if app.runs is None:
                    raise HTTPError(503, "upstream_unavailable", "the server is shutting down")
                body = await handler(request, app.runs, p.key)
            if body is None:
                raise request_timeout_error(app.config.policy.request_timeout_s)
        except Exception as exc:  # noqa: BLE001  (mapped to the error contract)
            return error_response(map_exception(exc, label), rid)
        return JSONResponse(body, headers={REQUEST_ID_HEADER: rid})

    async def read(request: Request, host: RunHost, key: ApiKey) -> dict[str, Any]:
        return await run_body(host, key.tenant_id, request.path_params["run_id"])

    def answer(approve: bool) -> Any:
        async def handler(request: Request, host: RunHost, key: ApiKey) -> dict[str, Any]:
            if key.scope not in ("approve", "admin"):
                raise HTTPError(403, "forbidden", "this API key lacks the 'approve' scope")
            pipeline = app._require_pipeline()
            decision = pipeline._parse(await pipeline._read_body(request), Decision)
            return await decide(host, key.tenant_id, request.path_params["run_id"], decision, approve, key.id)

        return handler

    async def get_ep(request: Request) -> Response:
        return await guarded(request, "GET /runs/{id}", read)

    async def approve_ep(request: Request) -> Response:
        return await guarded(request, "POST /runs/{id}/approve", answer(True))

    async def reject_ep(request: Request) -> Response:
        return await guarded(request, "POST /runs/{id}/reject", answer(False))

    return [
        Route(RUNS_PREFIX + "/{run_id}/approve", approve_ep, methods=["POST"]),
        Route(RUNS_PREFIX + "/{run_id}/reject", reject_ep, methods=["POST"]),
        Route(RUNS_PREFIX + "/{run_id}", get_ep, methods=["GET"]),
    ]
