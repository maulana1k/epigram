"""`GET /errors` and `GET /errors/{fingerprint}`: exceptions of the app, grouped by cause, from the dev recorder."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.studio.api._agent_text import error_text, secret_filter
from epigram.studio.api._common import Endpoint
from epigram.studio.api._recorder import entry_id, read, state
from epigram.studio.api.requests import timeline

if TYPE_CHECKING:
    from epigram.app import Epigram

LIMIT = 100
ROW = ("fingerprint", "type", "message", "where", "file", "line", "function", "count", "first_ts", "last_ts", "text",
       "request_id", "run_id", "job_id", "route")


def routes(app: Epigram) -> list[Endpoint]:
    async def api_errors(request: Request) -> Response:
        """One row per cause, the latest first, without the stack."""
        found = await read(app, "list_errors", [], LIMIT)
        return JSONResponse({"errors": [_row(e) for e in found], "limit": LIMIT, "recorder": await state(app)})

    async def api_error(request: Request) -> Response:
        """The latest occurrence of an error, or the one that `occurrence` names, with its stack. `agent`: the same as
        Markdown for a coding agent."""
        fingerprint, occurrence = request.path_params["fingerprint"], entry_id(request.query_params.get("occurrence"), "occurrence")
        found = await read(app, "get_error", None, fingerprint if occurrence is None else occurrence)
        if found is None or found["fingerprint"] != fingerprint:
            raise HTTPError(404, "not_found", "this error is no longer recorded")
        return JSONResponse({"error": found, "agent": error_text(found, await _around(app, found), secret_filter(app))})

    return [
        Endpoint("GET", "/errors", api_errors),
        Endpoint("GET", "/errors/{fingerprint}", api_error),
    ]


def _row(e: dict[str, Any]) -> dict[str, Any]:
    return {k: e.get(k) for k in ROW}


async def _around(app: Epigram, e: dict[str, Any]) -> dict[str, Any] | None:
    """Everything that the request or job of an error did, or None when nothing of it is left."""
    if not (id := e["request_id"]):
        return None
    try:
        return await timeline(app, id)
    except HTTPError:
        return None
