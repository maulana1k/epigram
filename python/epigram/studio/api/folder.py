"""`GET /folder`: the folder of the app, for links that open a file in an editor."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram


def routes(app: Epigram) -> list[Endpoint]:
    async def api_folder(request: Request) -> Response:
        return JSONResponse({"folder": str(app.root.resolve())})

    return [
        Endpoint("GET", "/folder", api_folder),
    ]
