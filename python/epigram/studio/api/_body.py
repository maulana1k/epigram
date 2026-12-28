"""The JSON body of a Studio request, with the size limit of the app's own routes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from starlette.requests import Request

if TYPE_CHECKING:
    from epigram.app import Epigram


async def read_body(app: Epigram, request: Request, model: type[BaseModel]) -> Any:
    pipeline = app._require_pipeline()
    return pipeline._parse(await pipeline._read_body(request), model)
