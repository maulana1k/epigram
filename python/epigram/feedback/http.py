"""`POST /feedback/{request_id}`. `/feedback` is a reserved path.

Body: ``{"score": -1 | 0 | 1, "label"?: str (at most 64 characters), "correction"?: str (at most 8 KiB of UTF-8)}``.
Answer: 202 ``{"request_id"}``. A bad body is 422 ``invalid_request`` (the message never echoes the body).

Policy pack of a plain route (decision A8): Content-Length check and body size limit, auth with the ``api`` scope,
the request bucket of the caller's limits profile, and the request timeout. No token or budget charge, and no lookup
of the request: the row is scoped to the posting key's tenant.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Annotated

import anyio
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route

from epigram.errors import HTTPError
from epigram.feedback import MAX_CORRECTION_BYTES, MAX_LABEL_CHARS, stored_texts
from epigram.runtime.pipeline import REQUEST_ID_HEADER, error_response, map_exception, new_request_id
from epigram.runtime.policy import RoutePolicy, deadline

if TYPE_CHECKING:  # pragma: no cover
    from epigram.app import Epigram
    from epigram.runtime.auth import Principal
    from epigram.runtime.pipeline import Pipeline

FEEDBACK_PREFIX = "/feedback"
MAX_REQUEST_ID = 128  # request ids epigram makes are 24 to 32 hex characters; a longer one cannot be ours


def is_reserved(path: str) -> bool:
    return path == FEEDBACK_PREFIX or path.startswith(FEEDBACK_PREFIX + "/")


class FeedbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    score: StrictInt
    label: Annotated[str, Field(max_length=MAX_LABEL_CHARS)] | None = None
    correction: str | None = None

    @field_validator("score")
    @classmethod
    def _score(cls, v: int) -> int:
        if v not in (-1, 0, 1):
            raise ValueError("score must be -1, 0 or 1")
        return v

    @field_validator("correction")
    @classmethod
    def _correction(cls, v: str | None) -> str | None:
        if v is not None and len(v.encode("utf-8", "surrogatepass")) > MAX_CORRECTION_BYTES:
            raise ValueError(f"correction must be at most {MAX_CORRECTION_BYTES} bytes of UTF-8")
        return v


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for e in exc.errors(include_input=False, include_url=False):  # never echo the body
        loc = ".".join(str(x) for x in e["loc"])
        msg = str(e["msg"]).removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "invalid feedback body"


def _check_request_id(request_id: str) -> None:
    if not request_id or len(request_id) > MAX_REQUEST_ID or not request_id.isascii() or not request_id.isprintable():
        raise HTTPError(422, "invalid_request", f"request id must be 1 to {MAX_REQUEST_ID} printable ASCII characters")


def routes(app: Epigram) -> list[BaseRoute]:
    async def post(request: Request, pipeline: Pipeline, principal: Principal) -> Response:
        request_id = request.path_params["request_id"]
        _check_request_id(request_id)
        store = app.feedback_store
        if store is None:
            raise HTTPError(503, "upstream_unavailable", "the server is shutting down")
        raw = await pipeline._read_body(request)
        try:
            body = FeedbackBody.model_validate_json(raw or b"{}")
        except ValidationError as exc:
            raise HTTPError(422, "invalid_request", _validation_message(exc)) from None
        label, correction = stored_texts(app.config, body.label, body.correction)
        await store.upsert(principal.tenant.id, request_id, principal.key.id, body.score, label, correction)
        return JSONResponse({"request_id": request_id}, status_code=202)

    async def endpoint(request: Request) -> Response:
        rid = new_request_id()
        try:
            pipeline: Pipeline = app._require_pipeline()
            dl = deadline(app.config.policy, RoutePolicy(), anyio.current_time())

            async def body() -> Response:
                pipeline._check_length(request)
                principal = await pipeline._auth(request)
                await pipeline.limiter.take_request(principal.key.id, principal.key.limits_profile)
                return await post(request, pipeline, principal)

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
            return error_response(map_exception(exc, "POST /feedback/{request_id}"), rid)
        response.headers[REQUEST_ID_HEADER] = rid
        return response

    return [Route(FEEDBACK_PREFIX + "/{request_id}", endpoint, methods=["POST"])]


__all__ = [
    "FEEDBACK_PREFIX",
    "FeedbackBody",
    "is_reserved",
    "routes",
]
