"""`GET /canary`: each model with a canary, one row per version."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram


def routes(app: Epigram) -> list[Endpoint]:
    async def api_canary(request: Request) -> Response:
        """`epigram canary status`: each model with a canary, one row per version, from the event log and feedback."""
        from epigram.cli.cmd_canary import status

        if app.sink is not None:
            await app.sink.flush()
        return JSONResponse({"canaries": await asyncio.to_thread(status, app.config)})

    return [
        Endpoint("GET", "/canary", api_canary),
    ]
