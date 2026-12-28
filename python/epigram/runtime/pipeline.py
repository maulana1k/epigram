"""Request pipeline with the secure-by-default policy pack (decision A8).

`handle_ai` order: request id, Content-Length check, auth (`api`, skipped with `unsafe_public`), read and parse the
body (size limit), input caps (`max_messages`, `max_input_tokens`), request and token buckets (skipped with
`unsafe_no_limits`), budget reservation of the worst-case cost (skipped with `unsafe_no_budget`), then Context +
handler and stream (SSE) or collect (JSON), cancel upstream on disconnect or timeout, then accounting and logging.
Accounting and logging run in `finally`, shielded from cancellation, and never raise into the response (decision D10).

Budget reservation (decision R5, `epigram.runtime.budgets`): before the handler (and before each metered `ctx.models` call)
the budget holds the worst case: the input estimate plus the output cap, at the priciest model of the fallback chain
(one call's price for per-call models). The first `ctx.model` call takes the hold of the request and tops it up from the
messages that are really sent; each further call holds its own (`_Own`, `_Meter`, called by `ResolvedModel` around every
call). Accounting releases the hold and records the real cost; a request that ends
without accounting releases it in `_finish`. Concurrent requests see each other's holds, so they cannot all pass a
budget that fits fewer of them.

`handle_plain` order: request id, Content-Length check, auth (skipped with `unsafe_public`), read and parse the body
when the handler takes one (size limit), the request bucket of the caller's limits profile (skipped with
`unsafe_no_limits`), then Context + handler.

The request timeout (`request_timeout_s` from the request start, off with `unsafe_no_timeout`) covers everything from
auth on, on both kinds of route: auth and the body read included, so a slow client cannot hold a request open.

Model calls through `ctx.models[name]` (`_MeteredModel`), on any route, get the per-call part of the pack: input caps,
the output cap, the token bucket (skipped with `unsafe_no_limits`), the budget reservation (skipped with `unsafe_no_budget`),
then cost recorded against the request's identity (the key, or `public:<METHOD> <path>` with `unsafe_public`). A
`ctx.models` stream that an AI handler returns is metered once, on the request's own account. The usage and cost of the
response and the record are the sum of these calls and of the `ctx.model` calls (`_Rec.spend`).

Streaming hot path (decision A12): the SSE response drives the upstream iterator itself (no StreamingResponse task
group, no generator per layer). Deltas that are already available when the next one is asked for are coalesced into one
ASGI send; the first delta is always sent on its own at once. The request deadline is one timer per stream and a
disconnect is one blocking `receive()` per stream; either cancels only the await on the upstream. The terminating chunk
goes out before accounting and the event record, which still complete in the same task before the request ends.

Traces and records: every request gets a `Trace` (`ctx.trace`; the trace
id comes from a valid incoming `traceparent` header, else a new one). Each step above is a span under the root
`epigram.request` (a step turned off by an `unsafe_*` option is a `skipped` span); every model attempt of a fallback chain
is an `epigram.model` span. The trace is stored inline in the `EV_REQUEST` record. `log_prompts`: `full` stores raw input
and output text, `redacted` (default) stores them PII-redacted with counts by kind in `pii`, `off` stores none; text in
custom span attributes and error messages follows the same setting. Redaction runs once, when the record is built after
the response has been sent, never per token. The metric series are declared in `epigram.runtime.metrics`; the tenant for BYOK key resolution is
set on each ResolvedModel as `key_tenant`.

`@predict` routes (`handle_predict`, reached through `handle_ai`): request id, Content-Length
check against the route's `max_body_bytes` (else `[server] max_body_bytes`), auth, body (JSON validated against
`input`; with `input=File` the raw body and its `Content-Type`, or a base64 JSON object; any other media type is 415
`unsupported_media_type`), request bucket, budget reservation of one call's worst case, then Context + handler
under the request deadline. `ctx.model.predict(...)` runs the fallback chain; every call is priced with
`models.base.cost_usd` (per call, per unit or per token) and recorded like any AI request. The response is
`{"output", "usage", "cost_usd", "request_id"}`, `output` validated against the route's `output` model. Records keep
only the media type, size and SHA-256 of `File` inputs (`[storage] log_media = "meta"`), or nothing (`"off"`).

`@cache` routes (see `epigram.runtime.cache`): after the input caps (or the body, for predict) the
exact cache is looked up (`epigram.cache` span). On a hit the request bucket is still charged, the token bucket, budget
check and handler are skipped, and the stored answer is replayed (one SSE delta plus `done`, or the JSON body) with
zero usage and cost; the record carries `cache: "exact"` and `saved_usd`, the usage row `cache_hits` and `saved_usd`.
On a miss (`cache: "miss"`) the route runs as usual and a successful, complete response is stored in `_finish`, after
it has been sent. Routes without `@cache` pay one dict lookup.

A `system` message in a body is refused with 422 `invalid_request` right after the body is parsed, before any limit
is charged, unless the route sets `unsafe_client_system`.

Order of the guards on input (decision R6): input caps, rate limit, hidden characters, `max_chars`, blocklist, PII, injection
rules, custom guards, cache lookup, classifier, budget, handler. The classifier comes after the cache lookup because a
stored answer exists only when the same text passed the same policy, which is part of the key. Checks that only observe
with a classifier run beside the model call or after the answer; when one is still running as the request ends, the event
record is written by a task the pipeline owns (`_finish_late`), and `drain` waits for it. A request a guard flagged keeps
no text in its record, its trace or the server log unless `[guard] log_flagged_text` is on.

Guards (see `epigram.runtime.guards`): `@chat`, `@generate` and `@predict` routes get their
resolved guards (decorators plus the `[guard]` defaults) once per route. Input guards run after the input caps and the
rate limit and before the cache lookup and the budget check (`epigram.guard.input` span), so a blocked input
(422 `guard_blocked`) counts against the request bucket but never reaches the cache or the budget, and the handler, the cache key and the record see the masked
request. Output guards run on the stream: each delta goes through an `OutputStream` (blocklist hold-back, then the
streaming PII masker) and only released text is sent, kept in `out_parts`, recorded and cached; held text is flushed
(masked) at the end and dropped on any error. A block before the first released byte is a plain 422; later it is an
SSE `error` event. Routes with a custom output guard or a `schema` are buffered: the complete answer goes through
blocklist, PII, the schema with `on_fail` (retry or fallback: the handler's last model call again, metered) and the
custom guards, then is sent at once (`output` added for schema routes). On schema routes the route's ResolvedModel (and an
`on_fail` fallback model) carries the JSON Schema, so every model attempt asks for it in its own way
(`epigram.guard.schema`); `epigram.model` spans of extra attempts carry `reason` (decision R5). The record carries `guard` (counts and actions, never
values); an `epigram.guard.output` span is added when the route has guard decorators or the guards acted. A scanner
error fails closed (500 `internal`), never releasing unscanned text.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import operator
import secrets
import time
import traceback
import typing
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Iterator, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import UTC, datetime
from typing import Any

import anyio
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from epigram import pii
from epigram.config import Config, ModelConfig
from epigram.context import BoundModel, Context
from epigram.conventions import di
from epigram.conventions.di import CallPlan
from epigram.conventions.discovery import RouteSpec
from epigram.conventions.prompts import PromptRegistry
from epigram.decorators import CACHE_ATTR
from epigram.errors import HTTPError, SchemaFailed, StartupError, UpstreamError
from epigram.guard.schema import json_schema
from epigram.models.base import estimate_text
from epigram.models.registry import ModelCall, ModelRegistry, ResolvedModel
from epigram.observe.trace import Trace, parse_traceparent
from epigram.runtime.agent_loop import RunDelta
from epigram.runtime.auth import Principal, authenticate, require_scope
from epigram.runtime.budgets import BudgetStore
from epigram.runtime.cache import (
    CachedResponse,
    CacheOptions,
    CacheStore,
    NotKeyable,
    body_identity,
    cache_options,
    request_key,
    route_digest,
    scope_for,
)
from epigram.runtime.costs import chain_worst_usd, cut_off_usage, usage_cost
from epigram.runtime.guards import (
    SCHEMA_RETRY,
    THREAD_CHARS,
    GuardPlan,
    JsonAnswer,
    OutputStream,
    check_complete,
    check_json,
    check_strings,
    deep_strings,
    flagged,
    is_long,
    new_report,
    off_loop,
    predict_texts,
    read_late,
    refuse_client_system,
    run_custom,
    run_input,
    schema_error,
    strings_of,
    unchecked,
    with_deep_strings,
    with_media,
    with_strings,
)
from epigram.runtime.limits import Limiter
from epigram.runtime.metrics import Metrics
from epigram.runtime.normalize import _bad, to_deltas, to_output
from epigram.runtime.policy import RoutePolicy, deadline, route_policy
from epigram.runtime.request_guards import RequestGuards
from epigram.runtime.runs import Run, RunHost
from epigram.sse import SSE_HEADERS, SSE_MEDIA_TYPE, delta_event, format_event
from epigram.storage.base import EventSink, MetadataStore
from epigram.storage.sqlite import PUBLIC_KEY_PREFIX, SqliteStore
from epigram.types import (
    Chat,
    Completion,
    Delta,
    EmbedRequest,
    File,
    Generate,
    Message,
    Prediction,
    Tensor,
    Usage,
    media_type_of,
)

log = logging.getLogger("epigram.pipeline")

REQUEST_ID_HEADER = "X-Request-Id"
RUN_ID_HEADER = "X-Epigram-Run-Id"  # on a response of an agent run that was saved, so its id is never a 404
BODY_TYPES: dict[str, type[BaseModel]] = {"chat": Chat, "generate": Generate, "embed": EmbedRequest}
# The output classifier's part of a request's reservation: how many calls a check of the longest answer takes, and the
# most tokens one of them has. The classifier cuts text into overlapping parts, a quarter of a part at most: of 256
# tokens for qwen3guard, of 4096 bytes for the others, 32 of those in one call for openai_moderation.
GUARD_PROMPT_TOKENS = 1024
GUARD_REPLY_TOKENS = 96
_BYTES_PER_TOKEN = 4


def moderation_calls(fmt: str, tokens: int) -> int:
    if fmt == "qwen3guard":
        return math.ceil(tokens / 192) or 1
    parts = math.ceil(tokens * _BYTES_PER_TOKEN / 3072) or 1
    return math.ceil(parts / 32) if fmt == "openai_moderation" else parts


MAX_BATCH = 64  # most SSE events coalesced into one ASGI send
_END: Any = object()  # end of the upstream iterator
_UNSET: Any = object()  # a route whose @cache plan is not computed yet
TRACEPARENT_HEADER = "traceparent"
# Error codes counted in epigram_policy_rejections_total{route,reason}: the steps of the policy pack (decision A8).
POLICY_CODES = frozenset(
    {"unauthorized", "forbidden", "input_too_large", "rate_limited", "budget_exceeded", "request_timeout"}
)


def new_request_id() -> str:
    """uuid7-like: nanosecond clock in hex, then 8 random hex characters (sortable by time)."""
    return f"{time.time_ns():x}{secrets.token_hex(4)}"


def error_body(code: str, message: str, request_id: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "request_id": request_id}}


def error_response(err: HTTPError, request_id: str) -> JSONResponse:
    headers = {**err.headers, REQUEST_ID_HEADER: request_id}
    return JSONResponse(error_body(err.code, err.message, request_id), status_code=err.status, headers=headers)


def _is_timeout(exc: UpstreamError) -> bool:
    msg = str(exc)
    prefix = "upstream request failed: "
    return msg.startswith(prefix) and "Timeout" in msg[len(prefix):].split(":", 1)[0]


def map_exception(exc: BaseException, handler: str = "?", quiet: bool = False) -> HTTPError:
    """Any exception to the HTTP error contract. Provider details stay in the server log; with `quiet` the log gets the
    exception type and where it was raised, not its message, which may quote text of the request."""
    if isinstance(exc, HTTPError):
        return exc
    if quiet:
        kind = type(exc).__name__
        if not isinstance(exc, (UpstreamError, StartupError)):
            frames = "".join(traceback.format_tb(exc.__traceback__))
            log.error("unhandled error in %s: %s (message left out: guards)\n%s", handler, kind, frames)
            return HTTPError(500, "internal", "internal error")
        log.warning("model call failed in %s: %s (message left out: guards)", handler, kind)
        if isinstance(exc, UpstreamError) and _is_timeout(exc):
            return HTTPError(504, "timeout", "the model did not respond in time")
        return HTTPError(503, "upstream_unavailable", "no model in the fallback chain is available"
                         if isinstance(exc, UpstreamError) else "model unavailable")
    if isinstance(exc, UpstreamError):
        log.warning("upstream failure in %s: %s", handler, exc)
        if _is_timeout(exc):
            return HTTPError(504, "timeout", "the model did not respond in time")
        return HTTPError(503, "upstream_unavailable", "no model in the fallback chain is available")
    if isinstance(exc, StartupError):  # e.g. a local model whose file is missing
        log.warning("model unavailable in %s: %s", handler, exc)
        return HTTPError(503, "upstream_unavailable", "model unavailable")
    log.error("unhandled error in %s", handler, exc_info=exc)
    return HTTPError(500, "internal", "internal error")


def request_timeout_error(timeout_s: float) -> HTTPError:
    return HTTPError(504, "request_timeout", f"the request did not finish within {timeout_s:g} seconds")


def _usage_json(u: Usage) -> dict[str, Any]:
    return {"tokens_in": u.tokens_in, "tokens_out": u.tokens_out, "tokens_cached": u.tokens_cached, "estimated": u.estimated}


def _cache_kw(rec: _Rec) -> dict[str, Any]:
    """`add_usage` keywords of a cache hit; none otherwise."""
    return {"cache_hits": 1, "saved_usd": rec.saved_usd} if rec.cache == "exact" else {}


def _units_kw(usage: Usage) -> dict[str, Any]:
    """`add_usage` keyword for units: passed only when there are units, so token-priced rows stay as before."""
    return {"units": usage.units} if usage.units else {}


_FILE_ADAPTER: TypeAdapter[File] = TypeAdapter(File)
_JSON_TYPES = ("application/json",)


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _is_json(media: str) -> bool:
    return media in _JSON_TYPES or (media.startswith("application/") and media.endswith("+json"))


def unsupported_media(message: str) -> HTTPError:
    return HTTPError(415, "unsupported_media_type", message)


def _media_meta(f: File) -> dict[str, Any]:
    """What a record keeps of a File with `log_media = "meta"`: never the bytes, and of the media type only
    `type/subtype`. A client writes it, so one that holds personal data or a key is left out."""
    media = media_type_of(f.media_type)
    if media is not None and pii.scan(f.media_type.replace("/", " ")):
        media = None
    return {"media_type": media, "size": f.size, "sha256": f.sha256}


def _handler_name(spec: RouteSpec) -> str:
    return f"{spec.method.upper()} {spec.path} ({spec.file})"


class _Meter:
    """The per-call policy pack for `ctx.models[name]` calls of one request (decision A8): input caps, output cap,
    token bucket (off with `unsafe_no_limits`), budget check (off with `unsafe_no_budget`), cost recorded."""

    __slots__ = ("guard", "ident", "pipeline", "pol", "prepaid", "profile", "rec", "repeat")

    def __init__(self, pipeline: Pipeline, rec: _Rec, pol: RoutePolicy, guard: bool = False, prepaid: bool = False,
                 repeat: bool = False):
        assert rec.limit_id is not None
        self.pipeline = pipeline
        self.rec = rec
        self.pol = pol
        self.guard = guard  # a classifier call of epigram's own: priced and budgeted, no input caps, no token bucket
        self.repeat = repeat  # an `on_fail` call: the caps held for the client's input, not for what the handler added
        self.prepaid = prepaid  # its worst case is part of the request's own reservation
        self.ident, self.profile = rec.limit_id, rec.limit_profile

    def cap(self, model: ResolvedModel, opts: dict[str, Any]) -> int:
        """Cap `max_tokens` in `opts` at `max_output_tokens` (set it when a model default is above the cap) and
        return the most output tokens the call can produce."""
        config = self.pipeline.config
        cap = config.policy.max_output_tokens
        mt = opts.get("max_tokens")
        if mt is not None:
            if mt > cap:
                opts["max_tokens"] = cap
            return min(mt, cap)
        if any(config.models[n].max_tokens > cap for n in model.names):
            opts["max_tokens"] = cap
        return min(config.models[model.names[0]].max_tokens, cap)

    # -- CallAccount: around every call of a model
    async def begin(self, model: ResolvedModel, messages: list[Message] | None, opts: dict[str, Any]) -> ModelCall:
        await self._begun()
        est_in = 0
        if messages is not None:
            est_in = model.estimate_sent(messages, opts)
            if not self.guard and not self.repeat:  # the caps hold for the messages, not for the app's system text
                plain = opts.get("system") is None and model.output_schema is None
                self.pipeline._check_inputs(messages, est_in if plain else model.estimate_tokens(messages))
        return await self._reserve(model, messages is None, est_in, opts.get("max_tokens"))

    async def _begun(self) -> None:
        rec = self.rec
        if not self.guard:  # also a call that is refused: the handler asked a model, so its answer is not priced
            rec.began += 1
        if rec.own is not None and rec.own.ended:  # an earlier call costs less than what it still holds
            await rec.own.flush()

    async def _reserve(self, model: ResolvedModel, predict: bool, est_in: int, max_tokens: int | None,
                       tokens: int = 0, held: float = 0.0) -> ModelCall:
        """Debit the token bucket (input estimate plus output cap) and hold the worst case of the call against the
        budget, at the priciest model of the chain (decision R5). `tokens` and `held` are taken already."""
        p = self.pipeline
        cfgs = [p.config.models[n] for n in model.names]
        cap = p.config.policy.max_output_tokens
        taken = 0
        if not self.pol.unsafe_no_limits and not self.guard and not predict:
            need = est_in + (min(cfgs[0].max_tokens, cap) if max_tokens is None else max_tokens)
            if need > tokens:
                await p.limiter.take_tokens(self.ident, self.profile, need - tokens)
                taken = need - tokens
        if not self.pol.unsafe_no_budget and not self.prepaid:
            worst = chain_worst_usd(cfgs, est_in, 0 if predict else max_tokens, cap)
            if worst > held:
                try:
                    held += await p.budgets.reserve(self.ident, self.profile, worst - held)
                except BaseException:
                    if taken:
                        await p._safe(p.limiter.correct_tokens(self.ident, self.profile, taken, 0))
                    raise
        if not self.guard:
            self.rec.live += 1
        return ModelCall(model, est_in, tokens + taken, held)

    async def end(self, call: ModelCall) -> None:
        charge = self._ended(call)
        await self.settle(call, charge)

    def opened(self, stream: Any) -> None:
        self.rec.open_streams.add(stream)

    def closed(self, stream: Any) -> None:
        self.rec.open_streams.discard(stream)

    def _ended(self, call: ModelCall) -> tuple[Usage, float] | None:
        """What a call costs, None when nothing is to be paid. Goes to its span and to the sum of the request."""
        rec = self.rec
        if not self.guard:
            rec.live -= 1
        try:
            cfg = self.pipeline.config.models[call.name]
            usage = self._usage(call, cfg)
            if usage is None:
                return None
            cost = usage_cost(cfg, usage)
        except Exception:
            log.exception("usage finalization failed for a model call of %s", rec.request_id)
            return None
        if call.seen is not None:
            call.seen.charge(usage, cost)
        if call.span is not None and call.span[1] >= 0:  # -1: over [observe] max_spans
            rec.tr._usage[call.span[1]] = (usage, cost)
        if not self.guard and not rec.accounted:
            rec.spend(call.name, usage, cost)
        return usage, cost

    @staticmethod
    def _usage(call: ModelCall, cfg: ModelConfig) -> Usage | None:
        """The reported usage. Without one, an estimate from the text that was sent and produced, or None for a call
        that failed before it produced anything."""
        usage = call.usage
        if usage is not None and not (usage.estimated and usage.tokens_in == 0 and usage.tokens_out == 0):
            return usage
        if usage is None and not call.parts and not call.cut:
            return None
        text = "".join(call.parts)
        units = cut_off_usage(cfg, 0).units if call.cut else usage.units if usage is not None else 0.0
        return Usage(tokens_in=call.est_in, tokens_out=estimate_text(text, cfg) if text else 0, estimated=True, units=units)

    async def settle(self, call: ModelCall, charge: tuple[Usage, float] | None) -> None:
        """Correct the token bucket, release the budget hold and record the cost (also with `unsafe_no_budget`).
        `charge` None: refund the estimate. Shielded; never raises (decision D10)."""
        p = self.pipeline
        held, call.held = call.held, 0.0
        with anyio.CancelScope(shield=True):
            usage, cost = charge if charge is not None else (None, 0.0)
            if call.estimate:
                actual = usage.tokens_in + usage.tokens_out if usage is not None else 0
                await p._safe(p.limiter.correct_tokens(self.ident, self.profile, call.estimate, actual))
            if held or cost:
                await p._safe(p.budgets.settle(self.ident, held, cost))
            if usage is not None:
                source = {} if call.key_source == "env" else {"key_source": call.key_source}
                await p._book(self.rec, call.name, usage, cost, {**source, **_units_kw(usage)})


class _Own(_Meter):
    """The account of the request's own calls: `ctx.model`, and a `ctx.models` stream that is the response. The first
    one uses what the pipeline reserved for the request, and reserves only what it needs on top. Calls are settled when
    the next one starts or when the request ends, so that nothing waits for bookkeeping before the last byte."""

    __slots__ = ("ended",)

    def __init__(self, pipeline: Pipeline, rec: _Rec, pol: RoutePolicy):
        super().__init__(pipeline, rec, pol)
        self.ended: list[tuple[ModelCall, tuple[Usage, float] | None]] = []

    async def begin(self, model: ResolvedModel, messages: list[Message] | None, opts: dict[str, Any]) -> ModelCall:
        rec = self.rec
        await self._begun()
        tokens, rec.token_estimate = rec.token_estimate, 0
        held, rec.call_held = rec.call_held, 0.0
        try:
            if messages is None:
                est_in = 0
            elif opts.get("system") is None and model.output_schema is None and rec.sent is not None and (
                messages is rec.sent or (len(messages) == len(rec.sent) and all(map(operator.is_, messages, rec.sent)))
            ):
                est_in = rec.est_in  # the messages of the client: counted already
            else:
                est_in = model.estimate_sent(messages, opts)
            return await self._reserve(model, messages is None, est_in, opts.get("max_tokens"), tokens, held)
        except BaseException:  # refused: what the request holds is there for another call
            if rec.accounted:  # the request ended meanwhile, so nobody else releases it
                await self.settle(ModelCall(model, 0, tokens, held), None)
            else:
                rec.token_estimate += tokens
                rec.call_held += held
            raise

    async def end(self, call: ModelCall) -> None:
        charge = self._ended(call)
        if charge is not None:
            self.rec.answered_by = call.name
        self.ended.append((call, charge))
        if self.rec.accounted:  # the request has ended: a task of the handler made this call
            await self.flush()

    async def flush(self) -> None:
        ended, self.ended = self.ended, []
        for call, charge in ended:
            await self.settle(call, charge)


class _MeteredStream:
    """A `ctx.models[name].stream(...)` iterator. An AI handler that returns it hands it to the request's own
    account (`adopt`); otherwise its first step runs the per-call checks and its end records the cost."""

    __slots__ = ("_gen", "adopted", "model", "started")

    def __init__(self, owner: _MeteredModel, messages: list[Message], opts: dict[str, Any]):
        self.model = owner.model
        self.adopted = False
        self.started = False
        self._gen = owner._stream(self, messages, opts)

    def adopt(self, own: _Own) -> bool:
        """The stream is the response: it goes on the request's own account, unless it was read already."""
        if self.started:
            return False
        self.adopted = True
        self.model = own.pipeline._sibling(self.model, own.rec, own)
        return True

    def __aiter__(self) -> _MeteredStream:
        return self

    def __anext__(self) -> Awaitable[Delta]:
        return self._gen.__anext__()

    def aclose(self) -> Awaitable[None]:
        return self._gen.aclose()


class _MeteredModel:
    """What `ctx.models[name]` returns: the ResolvedModel's API with the per-call policy pack (`_Meter`)."""

    __slots__ = ("meter", "model")

    def __init__(self, model: ResolvedModel, meter: _Meter):
        self.model = model
        self.meter = meter
        model.account = meter

    @property
    def names(self) -> list[str]:
        return self.model.names

    @property
    def served_by(self) -> str | None:
        return self.model.served_by

    @property
    def prefix_scope(self) -> str | None:
        return self.model.prefix_scope

    def estimate_tokens(self, messages: list[Message]) -> int:
        return self.model.estimate_tokens(messages)

    def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:
        guards = self.meter.rec.guards
        if guards is not None and guards.active:
            messages, opts = guards.outgoing(messages, opts)
        return _MeteredStream(self, messages, opts)

    async def _stream(self, owner: _MeteredStream, messages: list[Message], opts: dict[str, Any]) -> AsyncIterator[Delta]:
        owner.started = True
        guards = self.meter.rec.guards
        if guards is not None:
            guards.sent(messages, opts)
        self.meter.cap(owner.model, opts)
        async with contextlib.aclosing(owner.model.stream(messages, **opts)) as inner:
            async for d in inner:
                yield d

    async def complete(self, messages: list[Message], **opts: Any) -> Completion:
        meter = self.meter
        guards = meter.rec.guards
        if guards is not None and guards.active and not meter.guard:
            messages, opts = guards.outgoing(messages, opts)
            guards.sent(messages, opts)
        meter.cap(self.model, opts)
        return await self.model.complete(messages, **opts)

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        return await self.model.predict(inputs, **opts)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self.model.embed(texts)


def _guard_problem(exc: Exception) -> str:
    """Why a call of the safety model failed, for the log: plain words, and no message of the model or provider."""
    if isinstance(exc, UpstreamError):
        if "queue is full" in str(exc):  # the local engines' own words
            return "its queue is full, because too many checks run at once; raise max_seqs of the model"
        return "it did not answer in time" if _is_timeout(exc) else "it is not available"
    if isinstance(exc, HTTPError):
        return f"it refused the call ({exc.code})"
    if isinstance(exc, StartupError):
        return "it is not loaded"
    return f"its call failed with {type(exc).__name__}"


class _GuardModel(_MeteredModel):
    """The safety model as `Classifier.check` gets it. One check makes several calls at once, so each call gets a
    ResolvedModel of its own (which model served it and whose key it used are kept there) and settles its own cost.
    The classifier turns every failure into its own error, so what matters is kept here: `refused`, the 402 of a
    budget that is used up, and `problem`, why a call failed."""

    __slots__ = ("fresh", "problem", "refused")

    def __init__(self, fresh: Callable[[], ResolvedModel], meter: _Meter):
        super().__init__(fresh(), meter)
        self.fresh = fresh
        self.refused: HTTPError | None = None
        self.problem: str | None = None

    async def _keep(self, aw: Awaitable[Any]) -> Any:
        try:
            return await aw
        except Exception as exc:
            if isinstance(exc, HTTPError) and exc.code == "budget_exceeded":
                self.refused = exc
            elif self.problem is None:
                self.problem = _guard_problem(exc)
            raise

    async def complete(self, messages: list[Message], **opts: Any) -> Completion:
        return await self._keep(_MeteredModel(self.fresh(), self.meter).complete(messages, **opts))

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        return await self._keep(_MeteredModel(self.fresh(), self.meter).predict(inputs, **opts))


class _ModelsView(Mapping[str, Any]):
    """`ctx.models[name]`: resolves through the registry on first access (one ResolvedModel per request), wrapped in
    `_MeteredModel` so every call gets the per-call policy pack."""

    def __init__(
        self,
        registry: ModelRegistry,
        meter: _Meter,
        seed: dict[str, ResolvedModel] | None = None,
        prefix_scope: str | None = None,
    ):
        self._registry = registry
        self._meter = meter
        self._seed = seed or {}  # picked already (the route's model): calls get a copy with an account of their own
        self._cache: dict[str, _MeteredModel] = {}
        self._prefix_scope = prefix_scope

    def __getitem__(self, name: str) -> Any:
        found = self._cache.get(name)
        if found is None:
            if name not in self._registry.config.models:
                raise KeyError(name)
            rec = self._meter.rec
            seed = self._seed.get(name)
            if seed is not None:
                resolved = self._meter.pipeline._sibling(seed, rec, self._meter)
            else:
                resolved = self._registry.pick(name, rec.tenant_id, rec.principal.key.id if rec.principal else None)
                resolved.prefix_scope = self._prefix_scope
                self._meter.pipeline._instrument(resolved, rec)
            found = self._cache[name] = _MeteredModel(resolved, self._meter)
        return found

    def __iter__(self) -> Iterator[str]:
        return iter(self._registry.config.models)

    def __len__(self) -> int:
        return len(self._registry.config.models)


def _key_source(model: Any) -> str:
    """The key source a model call used (set by BYOK key resolution as `key_source_used`), else "env"."""
    return getattr(model, "key_source_used", None) or "env"


def _key_source_kw(model: Any) -> dict[str, Any]:
    """`add_usage` keyword for the key source: passed only for tenant keys, so the default row stays "env"."""
    ks = _key_source(model)
    return {} if ks == "env" else {"key_source": ks}


class _ModelSpans:
    """The `ResolvedModel.observer` of one request's fallback chain: each model attempt is an `epigram.model` span (attrs
    `model`, `attempt`, `outcome`, `ttft_ms`, `key_source`) plus the per-model metrics. An attempt that
    exists because something failed carries `reason` (decision R5): `upstream_error` (the previous model of the chain failed
    before its first token), `schema_retry` or `schema_fallback` (a schema route's `on_fail`). A classifier call of a
    guard has the reason `guard`. A job or an eval has no trace: its calls count in the metrics and have no span."""

    __slots__ = ("owner", "pipeline", "reason", "rec")

    def __init__(self, owner: ResolvedModel, pipeline: Pipeline, rec: _Rec, reason: str | None = None):
        self.owner, self.pipeline, self.rec, self.reason = owner, pipeline, rec, reason

    def begin(self, i: int) -> tuple[int, int, float]:
        rec, names = self.rec, self.owner.names
        if i > 0:
            try:
                self.pipeline.metrics.inc("epigram_fallbacks_total", rec.route, names[i - 1], names[i])
            except Exception:
                log.exception("metrics failed for %s", rec.request_id)
        tr = rec.trace
        if tr is None:
            return i, -1, time.perf_counter()
        attrs: dict[str, Any] = {"model": names[i], "attempt": i + 1}
        if self.owner.canary:
            attrs["canary"] = True
        if i > 0:
            attrs["reason"] = "upstream_error"
        elif self.reason is not None:
            attrs["reason"] = self.reason
        elif rec.model_reason is not None:
            attrs["reason"] = rec.model_reason
        span = tr._begin("epigram.model", tr._parent(), attrs)
        return i, span, time.perf_counter()

    def end(self, token: tuple[int, int, float], first: float | None, outcome: str) -> None:
        i, span, t0 = token
        rec, name = self.rec, self.owner.names[i]
        dur = time.perf_counter() - t0
        ks = _key_source(self.owner)
        attrs: dict[str, Any] = {"outcome": outcome, "key_source": ks}
        if first is not None:
            attrs["ttft_ms"] = round((first - t0) * 1000, 3)
        if rec.trace is not None:
            rec.trace._end(span, "ok" if outcome == "ok" else "error", attrs)
        try:
            m = self.pipeline.metrics
            m.inc("epigram_model_requests_total", name, outcome, "true" if self.owner.canary else "false")
            m.observe("epigram_model_latency_seconds", dur, name)
            if first is not None:
                m.observe("epigram_ttft_seconds", first - t0, name)
            m.inc("epigram_model_key_source_total", name, ks)
        except Exception:
            log.exception("metrics failed for %s", rec.request_id)


class _Predictor:
    """`ctx.model` of a `@predict` route: `predict` through the route model's fallback chain."""

    __slots__ = ("model",)

    def __init__(self, model: ResolvedModel):
        self.model = model

    @property
    def names(self) -> list[str]:
        return self.model.names

    @property
    def served_by(self) -> str | None:
        return self.model.served_by

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        return await self.model.predict(inputs, **opts)


class _Disconnected(Exception):
    """The client went away (or the server is draining); stop streaming."""


class _Stream:
    """One active SSE stream. A disconnect (or drain) and the request deadline interrupt only the await on the upstream,
    by cancelling the task while it waits there (`_wait`); otherwise they set a flag that the stream loop checks."""

    __slots__ = ("cancelled", "ctx", "deadline", "done", "expired", "interrupting", "task", "timeout_s", "timer",
                 "waiting")

    def __init__(self, ctx: Context, deadline: float = math.inf, timeout_s: float = 0.0):
        self.ctx = ctx
        self.cancelled = False  # client gone or server draining
        self.expired = False  # request deadline passed
        self.done = False
        self.deadline = deadline  # request timeout (event loop clock); +inf with unsafe_no_timeout
        self.timeout_s = timeout_s
        self.task: asyncio.Task[Any] | None = None  # the task awaiting the upstream (while `waiting`)
        self.waiting = False
        self.interrupting = False  # we cancelled `task` and have not seen the CancelledError yet
        self.timer: asyncio.TimerHandle | None = None
        if deadline != math.inf:
            self.timer = asyncio.get_running_loop().call_at(deadline, self._on_deadline)

    def _on_deadline(self) -> None:
        self.timer = None
        self.expired = True
        self._interrupt()

    def cancel(self) -> None:
        if not self.cancelled:
            self.cancelled = True
            self.ctx.mark_cancelled()
        self._interrupt()

    def _interrupt(self) -> None:
        if self.waiting and not self.interrupting and not self.done and self.task is not None:
            self.interrupting = True
            self.task.cancel()

    def close(self) -> None:
        self.done = True
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


class _Pending:
    """An awaitable already run up to its first suspension (see `_start`); awaiting it continues it in the current task,
    exactly like `yield from` (results, exceptions and cancellation pass through)."""

    __slots__ = ("first", "it")

    def __init__(self, it: Any, first: Any):
        self.it, self.first = it, first

    def __await__(self) -> Generator[Any, Any, Any]:
        it, value = self.it, self.first
        while True:
            try:
                sent = yield value
            except GeneratorExit:
                it.close()
                raise
            except BaseException as exc:  # noqa: BLE001  (thrown in by the task: pass it on)
                try:
                    value = it.throw(exc)
                except StopIteration as stop:
                    return stop.value
            else:
                try:
                    value = it.send(sent)
                except StopIteration as stop:
                    return stop.value

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.it.close()


def _start(aw: Awaitable[Any]) -> tuple[Any, _Pending | None]:
    """Run `aw` until it first suspends: `(result, None)` if it finished without waiting, else `(None, pending)`."""
    it = aw.__await__()
    try:
        first = it.send(None)
    except StopIteration as stop:
        return stop.value, None
    return None, _Pending(it, first)


def _poll(upstream: Any) -> tuple[Any, _Pending | None]:
    """The next upstream item if it is ready without waiting (`_END` at the end), else `(None, pending)`."""
    try:
        return _start(upstream.__anext__())
    except StopAsyncIteration:
        return _END, None


def _upstream(result: Any, name: str) -> Any:
    """The handler's stream as an async iterator of `Delta | str` (normalized per item by `_delta`)."""
    if hasattr(result, "__aiter__") and not isinstance(result, str):
        return result.__aiter__()
    return to_deltas(result, handler=name)


def _delta(item: Any, name: str) -> Delta:
    if type(item) is Delta or isinstance(item, Delta):
        return item
    if isinstance(item, str):
        return Delta(text=item)
    raise _bad(name, f"stream item of type {type(item).__name__}")


def _tool_event(d: RunDelta) -> bytes:
    assert d.call is not None
    call_id, tool, status = d.call
    return format_event("tool", {"id": call_id, "tool": tool, "status": status})


def _body(chunk: bytes) -> dict[str, Any]:
    return {"type": "http.response.body", "body": chunk, "more_body": True}


@dataclass
class _Rec:
    """Mutable per-request state for accounting and the event record."""

    request_id: str
    route: str
    method: str
    t0: float = field(default_factory=time.perf_counter)
    ts_ms: int = field(default_factory=lambda: time.time_ns() // 1_000_000)
    result: Any = None
    principal: Principal | None = None
    limit_id: str | None = None  # identity for limits, budgets and usage: the key id, or "public:<route>"
    limit_profile: str = "default"
    persist_usage: bool = False  # write usage rows: usage_daily for a key, public_usage_daily for a public route
    status: int = 200
    error_code: str | None = None
    invoked: bool = False
    resolved: ResolvedModel | None = None
    token_estimate: int = 0
    budget_held: float = 0.0  # reserved for output moderation that blocks, until accounting (decision R5)
    call_held: float = 0.0  # reserved for the handler's first model call, until that call takes it
    est_in: int = 0
    input_text: Any = None
    out_parts: list[str] = field(default_factory=list)  # text that may be sent, recorded and cached
    raw_parts: list[str] = field(default_factory=list)  # a buffered answer before its checks: only to count tokens
    finish_reason: str | None = None
    usage: Usage | None = None
    final_usage: Usage | None = None
    served_by: str | None = None
    cost_usd: float = 0.0
    ttft_ms: float | None = None
    cancelled: bool = False
    # The answer is whole and passed every check: set by `_complete` as the last step of each path, needed by the cache.
    complete: bool = False
    is_ai: bool = True
    finished: bool = False
    tenant_id: str | None = None
    trace: Trace | None = None
    stream_span: int = -1  # the epigram.stream span while it is open
    predict: bool = False  # a @predict route
    # The model calls of the handler and of `on_fail`, not those of the safety model
    own: _Own | None = None  # the account of ctx.model
    sent: list[Message] | None = None  # the client's messages that `est_in` counts
    began: int = 0
    live: int = 0  # begun and not ended
    spent: Usage | None = None  # the sum of their usage
    spent_usd: float = 0.0
    answered_by: str | None = None  # the model of the latest ctx.model call
    last_model: str | None = None  # the model of the latest call
    accounted: bool = False  # the sum is final: a call that ends later is only charged
    input_value: Any = None  # predict: the parsed input (pydantic model or File)
    output_value: Any = None  # predict: the checked JsonAnswer, or the stored JSON of a cache hit (`with_media`)
    large: bool = False  # predict: walking the input or output takes long, so a worker thread does it
    recorded: Any = None  # predict: what `_predict_record` made ahead of the record
    cache: str | None = None  # @cache routes: "miss" or "exact"
    cache_scope: str = ""
    cache_key: bytes | None = None  # set on a miss: where to store the response
    cache_ttl_s: float = 0.0
    saved_usd: float = 0.0  # a hit: the original cost of the replayed answer
    guard: dict[str, Any] | None = None  # record field `guard`; None on unguarded routes
    prompt: str | None = None  # record field `prompt`: the route's prompt= reference
    canary: bool = False  # record field `canary`: the route model was routed to its canary
    # model streams that hold a budget reservation and have not ended; `_finish` closes any the handler left open
    open_streams: set[Any] = field(default_factory=set)
    guard_plan: GuardPlan | None = None
    guards: RequestGuards | None = None  # classifier, ctx.untrusted; None once the record is written
    pol: RoutePolicy | None = None  # the route's policy, for calls epigram makes itself (the classifier)
    end: float | None = None  # when the request ended; its record may be written later
    og: OutputStream | None = None  # the output guard of a streamed answer
    schema_output: Any = None  # schema routes: the validated output model, then the checked JsonAnswer of it
    run: Run | None = None  # the agent run that is the response
    model_reason: str | None = None  # why the next model call happens ("schema_retry", "schema_fallback")
    scope: Any = None  # what the dev recorder keeps of this request; None in every other profile

    @property
    def tr(self) -> Trace:
        assert self.trace is not None
        return self.trace

    def fail(self, err: HTTPError) -> None:
        self.status, self.error_code = err.status, err.code

    def spend(self, model: str, u: Usage, usd: float) -> None:
        """Add a call to the sum of the request."""
        s, self.last_model = self.spent, model
        self.spent_usd += usd
        self.spent = u if s is None else Usage(
            tokens_in=s.tokens_in + u.tokens_in, tokens_out=s.tokens_out + u.tokens_out,
            estimated=s.estimated or u.estimated, tokens_cached=s.tokens_cached + u.tokens_cached,
            units=s.units + u.units, tokens_cache_write=s.tokens_cache_write + u.tokens_cache_write,
        )


class _SSE(Response):
    """The SSE response of an AI route: `run(send, raw_headers)` streams the body (see `Pipeline._stream`)."""

    media_type = SSE_MEDIA_TYPE

    def __init__(self, run: Callable[[Send, list[tuple[bytes, bytes]]], Awaitable[None]], headers: Mapping[str, str]):
        self.status_code = 200
        self.background = None
        self.init_headers({**SSE_HEADERS, **headers})
        self._run = run

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._run(send, self.raw_headers)


class Pipeline:
    def __init__(
        self,
        config: Config,
        store: MetadataStore,
        sink: EventSink,
        limiter: Limiter,
        budgets: BudgetStore,
        registry: ModelRegistry,
        metrics: Metrics,
        cache_store: CacheStore | None = None,
        prompts: PromptRegistry | None = None,
    ):
        self.config = config
        self.prompts = prompts  # prompts/ versions for ctx.prompt and the cache key
        self.store = store
        self.sink = sink
        self.limiter = limiter
        self.budgets = budgets
        self.registry = registry
        self.metrics = metrics
        self.active_streams = 0
        self._streams: set[_Stream] = set()
        self._body_types: dict[int, type[BaseModel] | None] = {}
        self._policies: dict[int, RoutePolicy] = {}
        self._names: dict[int, str] = {}
        # @cache: the store (default: SQLite on the metadata database, made on first use) and per route
        # its options and key digest, or None for a route without @cache
        self.cache_store = cache_store
        self._caches: dict[tuple[int, bool], tuple[CacheOptions, bytes] | None] = {}
        self._uncached: set[str] = set()  # routes with a body that has no key, each named once in the log
        self._pii_kinds = tuple(config.pii.detectors)
        # guards: per route its GuardPlan, or None for plain and @embed routes
        self._guard_plans: dict[int, GuardPlan | None] = {}
        self._default_plan: GuardPlan | None = None
        self.runs: RunHost | None = None  # set by the app: `ctx.model.run`
        self.recorder: Any = None  # epigram.observe.dev_recorder.DevRecorder, set by the app in the dev profile only
        self._late: set[asyncio.Task[None]] = set()  # requests whose observing classifier is still running
        metrics.register_collector(
            "epigram_active_streams", "gauge", "SSE streams in flight.", lambda: [({}, self.active_streams)]
        )
        failures = getattr(sink, "failures", None)
        if failures is not None:
            metrics.register_collector(
                "epigram_event_write_failures_total",
                "counter",
                "Event records the event sink could not write.",
                lambda: [({}, getattr(sink, "failures", 0))],
            )

    # -- request plumbing ----------------------------------------------
    def _check_length(self, request: Request, limit: int | None = None) -> None:
        raw = request.headers.get("content-length")
        if raw is not None:
            try:
                n = int(raw)
            except ValueError:
                raise HTTPError(422, "invalid_request", "invalid Content-Length header") from None
            if n > (limit or self.config.server.max_body_bytes):
                raise self._too_large(limit)

    def _too_large(self, limit: int | None = None) -> HTTPError:
        return HTTPError(422, "invalid_request", f"request body exceeds {limit or self.config.server.max_body_bytes} bytes")

    async def _read_body(self, request: Request, limit: int | None = None) -> bytes:
        limit = limit or self.config.server.max_body_bytes
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise self._too_large(limit)
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _parse(raw: bytes, model: type[BaseModel | File]) -> Any:
        try:
            if model is File:
                return _FILE_ADAPTER.validate_json(raw or b"")
            return read_late(model.model_validate_json(raw or b""), model)  # type: ignore[union-attr]
        except ValidationError as exc:
            parts = []
            for e in exc.errors(include_input=False, include_url=False):
                loc = ".".join(str(x) for x in e["loc"])
                parts.append(f"{loc}: {e['msg']}" if loc else str(e["msg"]))
            raise HTTPError(422, "invalid_request", "; ".join(parts) or "invalid request body") from None

    async def _auth(self, request: Request) -> Principal:
        p = await authenticate(self.store, request.headers.get("authorization"), self.config.profile)
        require_scope(p, "api")
        return p

    def _plain_body_type(self, plan: CallPlan) -> type[BaseModel] | None:
        key = id(plan)
        if key not in self._body_types:
            found = None
            for step in plan.steps:
                if step.kind == "body":
                    found = typing.get_type_hints(plan.handler).get(step.name)
            self._body_types[key] = found
        return self._body_types[key]

    def _name(self, spec: RouteSpec) -> str:
        name = self._names.get(id(spec))
        if name is None:
            name = self._names[id(spec)] = _handler_name(spec)
        return name

    # -- policy pack -----------------------------------------------
    def _policy(self, spec: RouteSpec) -> RoutePolicy:
        key = id(spec)
        pol = self._policies.get(key)
        if pol is None:
            pol = self._policies[key] = route_policy(spec)
        return pol

    async def _identify(self, request: Request, spec: RouteSpec, rec: _Rec, pol: RoutePolicy) -> Principal | None:
        """Auth, or with `unsafe_public` no auth at all: no key, no tenant, and one shared limits and budget identity
        per route (`public:<METHOD> <path>`, limits profile `default`)."""
        if pol.unsafe_public:
            rec.tr._skipped("epigram.auth", "unsafe_public")
            rec.limit_id = f"{PUBLIC_KEY_PREFIX}{spec.method.upper()} {spec.path}"
            rec.limit_profile = "default"
            rec.persist_usage = True  # its spend is stored apart from key usage, so the budget survives a restart
            return None
        with rec.tr._step("epigram.auth"):
            rec.principal = principal = await self._auth(request)
        rec.limit_id, rec.limit_profile, rec.persist_usage = principal.key.id, principal.key.limits_profile, True
        rec.tenant_id = principal.tenant.id if principal.tenant is not None else None
        return principal

    def _check_inputs(self, messages: list[Message], est_in: int) -> None:
        pc = self.config.policy
        if len(messages) > pc.max_messages:
            raise HTTPError(
                413, "input_too_large", f"the request has {len(messages)} messages; the limit is {pc.max_messages}"
            )
        if est_in > pc.max_input_tokens:
            raise HTTPError(
                413, "input_too_large",
                f"the input is about {est_in} tokens; the limit is {pc.max_input_tokens}",
            )

    async def _admit(
        self, request: Request, spec: RouteSpec, rec: _Rec, pol: RoutePolicy, body_type: type[BaseModel] | None
    ) -> tuple[Principal | None, Any]:
        """Auth, then read and parse the body (when there is a body type). Run under the request deadline."""
        principal = await self._identify(request, spec, rec, pol)
        if body_type is None:
            return principal, None
        with rec.tr._step("epigram.body"):
            body = self._parse(await self._read_body(request), body_type)
            if not pol.unsafe_client_system:
                refuse_client_system(body, body_type)
            return principal, body

    async def _timed(self, dl: float, ctx: Context | None, aw: Any) -> Any:
        """Await `aw` under the request deadline; on timeout mark the request cancelled and raise 504."""
        if dl == math.inf:
            return await aw
        with anyio.CancelScope(deadline=dl) as scope:
            out = await aw
            if not scope.cancel_called:  # else a handler swallowed the cancellation: what it returned is cut off
                return out
        if ctx is not None:  # reached only when the deadline cancelled the await
            ctx.mark_cancelled()
        raise request_timeout_error(self.config.policy.request_timeout_s)

    # -- traces ----------------------------------------------------
    def _new_rec(self, request: Request, spec: RouteSpec, is_ai: bool) -> _Rec:
        rec = _Rec(request_id=new_request_id(), route=spec.path, method=request.method, is_ai=is_ai)
        rec.prompt = spec.options.get("prompt") if is_ai else None
        tr = rec.trace = Trace(
            parse_traceparent(request.headers.get(TRACEPARENT_HEADER)),
            max_spans=self.config.observe.max_spans,
            t0=rec.t0,
        )
        tr._begin("epigram.request", None)
        tr._base = 0
        self.watch(rec)
        return rec

    def watch(self, rec: _Rec, **ids: str) -> None:
        """From here on the dev recorder, if there is one, links to `rec` what this task and the tasks it starts do."""
        if self.recorder is not None:
            rec.scope = self.recorder.open(rec.request_id, rec.route, **ids)

    def _pick(self, name: str, rec: _Rec) -> ResolvedModel:
        """The route model for this request: the model itself or, for `canary_weight` of tenants, its canary.
        Before the budget, so the reservation prices the chain that will serve the request."""
        p = rec.principal
        resolved = self.registry.pick(name, rec.tenant_id, p.key.id if p is not None else None)
        rec.canary = resolved.canary
        return resolved

    def _instrument(self, resolved: ResolvedModel, rec: _Rec) -> None:
        """Per request: the tenant for BYOK key resolution, and the metrics and `epigram.model` span of each attempt."""
        resolved.key_tenant = rec.tenant_id  # type: ignore[attr-defined]
        resolved.observer = _ModelSpans(resolved, self, rec)
        if rec.scope is not None:
            resolved.tap = rec.scope.tap(rec)

    def _sibling(self, resolved: ResolvedModel, rec: _Rec, account: _Meter) -> ResolvedModel:
        """The same pick with an account and per-call state of its own."""
        new = copy.copy(resolved)
        new.observer, new.served_by, new.account = None, None, account
        self._instrument(new, rec)
        return new

    async def _call_handler(self, rec: _Rec, dl: float, ctx: Context, plan: CallPlan, request: Request, body: Any) -> Any:
        tr = rec.tr
        with tr._step("epigram.handler") as h:
            tr._base = max(h._i, 0)
            try:
                return await self._timed(dl, ctx, plan.call(request, ctx, body))
            finally:
                tr._base = 0

    def _open_stream_span(self, rec: _Rec) -> None:
        tr = rec.tr
        rec.stream_span = i = tr._begin("epigram.stream", 0)
        tr._base = max(i, 0)

    # -- AI routes -----------------------------------------------------
    async def handle_ai(self, request: Request, spec: RouteSpec, plan: CallPlan) -> Response:
        if spec.kind == "predict":
            return await self.handle_predict(request, spec, plan)
        rec = self._new_rec(request, spec, True)
        name = self._name(spec)
        pol = self._policy(spec)
        dl = deadline(self.config.policy, pol, anyio.current_time())
        watcher: asyncio.Task[None] | None = None
        stream_state: _Stream | None = None
        handed_off = False
        try:
            self._check_length(request)
            principal, body = await self._timed(dl, None, self._admit(request, spec, rec, pol, BODY_TYPES[spec.kind]))
            tenant = principal.tenant if principal is not None else None
            key = principal.key if principal is not None else None

            resolved = rec.resolved = self._pick(spec.options["model"], rec)
            # local prefix cache scope: the tenant, or a scope of its own for public (anonymous) requests
            resolved.prefix_scope = tenant.id if tenant is not None else ("" if principal is not None else "public:")
            self._instrument(resolved, rec)
            primary_cfg = self.config.models[resolved.names[0]]
            cap = self.config.policy.max_output_tokens
            decorator_opts = spec.options
            request_opts: dict[str, Any] = {}
            if spec.kind == "embed":
                messages = [Message(role="user", content=t) for t in body.input]
                max_tokens = 0
                rec.input_text = list(body.input)
            elif spec.kind == "generate":
                messages = [Message(role="user", content=body.prompt)]
                rec.input_text = body.prompt
            else:
                messages = list(body.messages)
                if self.config.storage.log_prompts != "off":  # stored raw or redacted (see _event_record)
                    rec.input_text = messages
            if spec.kind != "embed":
                # max_output_tokens caps the request and decorator max_tokens (and a model default above the cap)
                max_tokens = min(body.max_tokens or spec.options.get("max_tokens") or primary_cfg.max_tokens, cap)
                deco_mt = spec.options.get("max_tokens")
                over = deco_mt > cap if deco_mt is not None else any(
                    self.config.models[n].max_tokens > cap for n in resolved.names
                )
                if over:
                    decorator_opts = {**spec.options, "max_tokens": cap}
                req_mt = min(body.max_tokens, cap) if body.max_tokens is not None else None
                request_opts = {"max_tokens": req_mt, "temperature": body.temperature}
            tr = rec.tr
            gp = self._guard_plan(spec) if spec.kind != "embed" else None
            guards = rec.guards = RequestGuards(self, rec, gp)
            rec.pol = pol
            bound = BoundModel(resolved, decorator=decorator_opts, request=request_opts, guards=guards)
            rec.own = resolved.account = _Own(self, rec, pol)
            meter = _Meter(self, rec, pol)
            models = _ModelsView(self.registry, meter, {spec.options["model"]: resolved}, resolved.prefix_scope)
            ctx = Context(rec.request_id, key, tenant, self.config, models, bound, trace=tr, prompts=self.prompts,
                          guards=guards)
            if self.runs is not None and spec.kind != "embed":
                bound._run = self.runs.for_request(rec, spec, resolved, gp, ctx)

            with tr._step("epigram.policy"):
                rec.est_in, rec.sent = resolved.estimate_tokens(messages), messages
                self._check_inputs(messages, rec.est_in)

            # Order: input caps, rate limits, input guards, cache lookup, budget. A request an
            # input cap rejects uses no rate limit (policy pack); a request an input guard blocks uses the request
            # bucket (its token estimate is returned in `_finish`), and a rate-limited request never reaches the
            # guards, so custom input guards are throttled too. A @cache route takes the token bucket after the
            # lookup, on a miss only (a hit charges the request bucket only).
            ident, profile = rec.limit_id, rec.limit_profile
            assert ident is not None
            cplan = self._caches.get((id(spec), resolved.canary), _UNSET)
            if cplan is _UNSET:
                cplan = self._cache_plan(spec, resolved.names, resolved.canary)
            limits = not pol.unsafe_no_limits
            if not limits:
                tr._skipped("epigram.limits", "unsafe_no_limits")
            else:
                with tr._step("epigram.limits"):
                    await self.limiter.take_request(ident, profile)
                    if cplan is None:
                        await self._take_tokens(rec, ident, profile, rec.est_in + max_tokens)

            if gp is not None:
                rec.guard_plan = gp
                if gp.guards.output.schema is not None:  # every model attempt asks for the schema
                    resolved.output_schema = json_schema(gp.guards.output.schema)
                rec.guard = {"input": None, "output": None, "policy": gp.version}
                if gp.guards.unsafe_no_guard:
                    rec.guard["unsafe_no_guard"] = True
                if gp.input_active:  # before the cache lookup and the budget check
                    masked = await self._timed(dl, ctx, self._input_guards(rec, gp, spec.kind, body, ctx))
                    if masked is not body:
                        body = masked
                        if spec.kind == "generate":
                            messages = [Message(role="user", content=body.prompt)]
                            rec.input_text = body.prompt
                        else:
                            messages = list(body.messages)
                            if self.config.storage.log_prompts != "off":
                                rec.input_text = messages
                        # the model gets the guarded text: the input caps hold for it too (a custom guard's
                        # replacement can be longer), and the budget is estimated from it
                        rec.est_in, rec.sent = resolved.estimate_tokens(messages), messages
                        self._check_inputs(messages, rec.est_in)

            hit: CachedResponse | None = None
            if cplan is not None:
                creq = [[m.role, m.content] for m in messages] if spec.kind == "chat" else body.prompt
                hit = await self._cache_lookup(
                    rec, cplan, principal, [spec.kind, creq, max_tokens, body.max_tokens, body.temperature, request.path_params]
                )
                if hit is None and limits:
                    with tr._step("epigram.limits"):
                        await self._take_tokens(rec, ident, profile, rec.est_in + max_tokens)
            if hit is not None:
                return self._replay(rec, hit, body.stream)
            if gp is not None and gp.in_blocks:  # the classifier: nothing else is spent on what it refuses
                await self._timed(dl, ctx, self._moderate_input(rec, guards, [m.content for m in messages]))
            if pol.unsafe_no_budget:
                tr._skipped("epigram.budget", "unsafe_no_budget")
            else:
                with tr._step("epigram.budget"):
                    explicit = None if spec.kind == "embed" else (body.max_tokens or spec.options.get("max_tokens"))
                    worst = chain_worst_usd(
                        [self.config.models[n] for n in resolved.names], rec.est_in,
                        max_tokens if spec.kind == "embed" or explicit else None, cap,
                    )
                    await self._hold(rec, worst, self._moderation_worst(gp, max_tokens))

            rec.invoked = True
            if gp is not None and gp.guards.input.moderation:
                guards.watch_input([m.content for m in messages])
            guards.last_call = None  # an input guard's own call is not the handler's
            result = rec.result = await self._call_handler(rec, dl, ctx, plan, request, body)
            if type(result) is _MeteredStream and result.adopt(rec.own):
                rec.resolved = result.model  # a ctx.models stream returned as the response: priced by its model
            if type(result) is Run:
                rec.run = result

            if spec.kind == "embed":
                return await self._embed_response(rec, result, name)
            if gp is not None and gp.buffered:  # custom output guard or schema: checked complete (F409)
                self._open_stream_span(rec)
                await self._timed(dl, ctx, self._collect(rec, to_deltas(result, handler=name), rec.raw_parts))
                await self._sum_usage(rec)  # before a schema retry, which can be served by another model of the chain
                await self._timed(dl, ctx, self._output_complete(rec, gp, ctx, max_tokens, spec))
                await self._sum_usage(rec)  # with the calls of `on_fail`
                self._complete(rec)
                return self._buffered_response(rec, body.stream)
            og = rec.og = gp.stream(guards.system) if gp is not None else None
            if not body.stream:
                self._open_stream_span(rec)
                deltas = to_deltas(result, handler=name)
                await self._timed(dl, ctx, self._collect(rec, deltas) if og is None else self._collect_guarded(rec, deltas, og))
                await self._sum_usage(rec)
                self._complete(rec)
                return JSONResponse(
                    {
                        "text": "".join(rec.out_parts),
                        "finish_reason": rec.finish_reason or "stop",
                        "usage": _usage_json(rec.final_usage),  # type: ignore[arg-type]
                        "model": rec.served_by,
                        "cost_usd": rec.cost_usd,
                        "request_id": rec.request_id,
                        **await self._run_kw(rec),
                    },
                    headers={REQUEST_ID_HEADER: rec.request_id, **self._run_header(rec)},
                )

            # Streaming: read the first delta before committing to a 200, so failures before the first token
            # (after fallback has been tried) are plain JSON errors. The deadline also bounds every later read.
            self._open_stream_span(rec)
            stream_state = _Stream(ctx, dl, self.config.policy.request_timeout_s)
            watcher = asyncio.create_task(self._watch_disconnect(request.receive, stream_state))
            upstream = _upstream(result, name)
            first = await self._first(upstream, stream_state, name)
            if og is not None and first is not None and first.text:  # a block here is still a plain 422
                first = Delta(text=og.feed(first.text), finish_reason=first.finish_reason, usage=first.usage)
            st, w = stream_state, watcher

            async def run(send: Send, raw_headers: list[tuple[bytes, bytes]]) -> None:
                await self._stream(send, raw_headers, request, rec, upstream, first, st, w, name)

            # The first delta is there, so an agent run is saved and has its id.
            response = _SSE(run, {REQUEST_ID_HEADER: rec.request_id, **self._run_header(rec)})
            handed_off = True
            return response
        except _Disconnected:
            rec.cancelled = True
            rec.status, rec.error_code = 499, None
            return Response(status_code=499, headers={REQUEST_ID_HEADER: rec.request_id})
        except Exception as exc:  # noqa: BLE001  (every failure maps to the error contract)
            err = self._map(rec, exc, name)
            rec.fail(err)
            failure = error_response(err, rec.request_id)
            failure.headers.update(self._run_header(rec))
            return failure
        except BaseException:
            self._abandoned(rec)
            raise
        finally:
            if not handed_off:
                if stream_state is not None:
                    stream_state.close()
                if watcher is not None:
                    watcher.cancel()
                await self._finish(request, rec)

    @staticmethod
    def _complete(rec: _Rec) -> None:
        """The last step of a path that produced an answer: it is whole and passed its checks. Not when the task was
        cancelled and a handler swallowed that: its answer ends where it was cut off."""
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            rec.cancelled = True
        else:
            rec.complete = True

    @staticmethod
    def _abandoned(rec: _Rec) -> None:
        """The task of the request was cancelled (a server shutdown) before there was a response."""
        rec.cancelled, rec.status = True, 499

    # -- guards ----------------------------------------
    async def _take_tokens(self, rec: _Rec, ident: str, profile: str, estimate: int) -> None:
        """Debit the token bucket with the pre-flight estimate (corrected to real usage, or returned, in `_finish`)."""
        await self.limiter.take_tokens(ident, profile, estimate)
        rec.token_estimate = estimate

    async def _hold(self, rec: _Rec, call_usd: float, moderation_usd: float) -> None:
        """Reserve the worst case of the handler's first model call and of the output moderation."""
        assert rec.limit_id is not None
        if await self.budgets.reserve(rec.limit_id, rec.limit_profile, call_usd + moderation_usd):  # 0: no budget
            rec.call_held, rec.budget_held = call_usd, moderation_usd

    def _guard_plan(self, spec: RouteSpec) -> GuardPlan | None:
        """The route's GuardPlan (None for unguarded kinds), resolved once. Bad guard use is refused at startup by
        the app; reaching it here (a pipeline built without the app) fails closed with 500 `internal`."""
        key = id(spec)
        try:
            return self._guard_plans[key]
        except KeyError:
            pass
        from epigram.conventions.guards import GuardOptionError

        try:
            plan = GuardPlan.for_route(spec, self.config)
        except GuardOptionError as exc:
            log.error("guards of %s cannot run: %s %s", spec.path, exc.code, exc)
            raise HTTPError(500, "internal", "internal error") from None
        self._guard_plans[key] = plan
        return plan

    def default_guards(self) -> GuardPlan:
        """The `[guard]` defaults, for `ctx.untrusted` on routes without guards, in jobs and in the console."""
        if self._default_plan is None:
            self._default_plan = GuardPlan.defaults(self.config)
        return self._default_plan

    def guard_model(self, rec: _Rec, name: str, prepaid: bool = False) -> _GuardModel:
        """The safety model for one check: charged to the request's identity, inside its budget, and not against its
        token rate limit. Its spans have the reason `guard`."""
        def fresh() -> ResolvedModel:
            resolved = self.registry.pick(name, rec.tenant_id, rec.principal.key.id if rec.principal else None)
            resolved.key_tenant = rec.tenant_id  # type: ignore[attr-defined]
            resolved.prefix_scope = rec.tenant_id or ("" if rec.principal is not None else "public:")
            resolved.observer = _ModelSpans(resolved, self, rec, "guard")
            if rec.scope is not None:
                resolved.tap = rec.scope.tap(rec, "guard")
            return resolved

        return _GuardModel(fresh, _Meter(self, rec, rec.pol or RoutePolicy(), guard=True, prepaid=prepaid))

    def _moderation_worst(self, gp: GuardPlan | None, max_tokens: int) -> float:
        """What output moderation that blocks may cost: reserved with the request, so an answer that is paid for is
        never lost because its check no longer fits the budget. (One that observes reserves its own.)"""
        if gp is None or not gp.out_blocks or gp.guards.classifier is None:
            return 0.0
        cc = gp.guards.classifier
        cfgs = [self.config.models[n] for n in self.registry.get(cc.model).names]
        one = chain_worst_usd(cfgs, GUARD_PROMPT_TOKENS, GUARD_REPLY_TOKENS, GUARD_REPLY_TOKENS)
        return one * moderation_calls(cc.format, max_tokens)

    async def _moderate_input(self, rec: _Rec, guards: RequestGuards, texts: list[str]) -> None:
        with rec.tr._step("epigram.guard.moderation"):
            await guards.input(texts)

    def count_checks(self, route: str, side: str, rep: dict[str, Any]) -> None:
        """The metrics of one side's audit report. Labels come from fixed lists, never from text."""
        try:
            for e in rep["checks"]:
                check = e["check"]
                self.metrics.inc("epigram_guard_checks_total", route, side, check, e["action"])
                if e["action"] == "error":
                    self.metrics.inc("epigram_guard_errors_total", check)
                if "ms" in e:
                    self.metrics.observe("epigram_guard_check_seconds", e["ms"] / 1000, check)
        except Exception:
            log.exception("guard metrics failed on %s", route)

    def _count_guards(self, rec: _Rec) -> None:
        if rec.guard is None:
            return
        for side in ("input", "output"):
            rep = rec.guard[side]
            if rep is not None:
                self.count_checks(rec.route, side, rep)
                if rec.is_ai and not (side == "output" and rec.predict and not rep["checks"]):
                    try:
                        self.metrics.inc("epigram_guard_actions_total", rec.route, side, rep["action"])
                    except Exception:
                        log.exception("metrics failed for %s", rec.request_id)

    def _map(self, rec: _Rec, exc: Exception, name: str) -> HTTPError:
        """`map_exception`; for a request a guard flagged, or whose scanner failed, the server log gets the exception
        type and where it was raised, not its message, which may quote the text."""
        if rec.scope is not None:
            rec.scope.error(exc, f"{rec.method} {rec.route}")
        if isinstance(exc, HTTPError):
            return exc
        quiet = not self.config.guard.log_flagged_text and (
            flagged(rec.guard)
            or (rec.og is not None and (rec.og.failed is not None or flagged({"output": rec.og.report()})))
            or (rec.guards is not None and rec.guards.pending)  # not known yet
        )
        return map_exception(exc, name, quiet)

    @staticmethod
    def _guard_attrs(rep: dict[str, Any], **extra: Any) -> dict[str, Any]:
        """Span attributes of a guard side: action, PII counts per kind (`pii.<kind>`), blocklist hits."""
        attrs: dict[str, Any] = {"action": rep["action"], "blocklist_hits": rep["blocklist"]}
        for kind, n in rep["pii"].items():
            attrs[f"pii.{kind}"] = n
        attrs.update(extra)
        return attrs

    async def _input_guards(self, rec: _Rec, gp: GuardPlan, kind: str, body: Any, ctx: Context) -> Any:
        """Run the input guards on the request texts; returns the body the handler gets (masked or replaced texts),
        the same object when nothing changed. Raises `GuardBlocked` (422)."""
        assert rec.guard is not None
        rep = rec.guard["input"] = new_report("input")
        names: list[str] = []
        deep = 0
        if kind == "chat":
            texts = [m.content for m in body.messages]
        elif kind == "generate":
            texts = [body.prompt]
        else:
            names, texts = predict_texts(body)
            if gp.guards.input.hidden_text or gp.guards.input.injection != "off":
                nested = await off_loop(rec.large, deep_strings, body)
                deep = len(nested)
                texts += nested
        before = list(texts)
        tr = rec.tr
        if gp.guards.decorated:
            with tr._step("epigram.guard.input") as step:
                try:
                    texts = await run_input(gp.guards.input, texts, ctx, rep, rec.route, deep)
                finally:
                    if step._i >= 0:
                        tr._set(step._i, self._guard_attrs(rep))
        else:  # only the [guard] defaults: a span when they found something, as for the output
            try:
                texts = await run_input(gp.guards.input, texts, ctx, rep, rec.route, deep)
            finally:
                if rep["action"] != "pass":
                    i = tr._begin("epigram.guard.input", tr._parent(), self._guard_attrs(rep))
                    tr._end(i, "error" if rep["action"] in ("block", "error") else None)
        if texts == before:
            return body
        if kind == "chat":
            msgs = [m if m.content == t else Message(role=m.role, content=t) for m, t in zip(body.messages, texts, strict=True)]
            return body.model_copy(update={"messages": msgs})
        if kind == "generate":
            return body.model_copy(update={"prompt": texts[0]})
        if deep and texts[len(names):] != before[len(names):]:
            body = await off_loop(rec.large, with_deep_strings, body, iter(texts[len(names):]))
        return body.model_copy(update=dict(zip(names, texts[:len(names)], strict=True)))

    async def _collect_guarded(self, rec: _Rec, agen: AsyncIterator[Delta], og: OutputStream) -> None:
        """`_collect` through the output stream guards: only released (masked) text is kept."""
        feed = og.feed
        try:
            async for d in agen:
                if d.text:
                    text = feed(d.text)
                    if text:
                        if rec.ttft_ms is None:
                            rec.ttft_ms = (time.perf_counter() - rec.t0) * 1000
                        rec.out_parts.append(text)
                if d.finish_reason is not None:
                    rec.finish_reason = d.finish_reason
                if d.usage is not None:
                    rec.usage = d.usage
            tail = og.finish()
            if tail:
                if rec.ttft_ms is None:
                    rec.ttft_ms = (time.perf_counter() - rec.t0) * 1000
                rec.out_parts.append(tail)
        finally:
            with anyio.CancelScope(shield=True):
                await _aclose(agen)

    async def _output_complete(
        self, rec: _Rec, gp: GuardPlan, ctx: Context, max_tokens: int, spec: RouteSpec
    ) -> None:
        """Output guards on a complete (buffered) answer: links and images, blocklist, PII, schema with `on_fail`, custom
        guards, moderation that blocks.
        Retry asks the route's model again with the validation error appended as a user message; fallback asks the
        named model. Both repeat the messages and options of the handler's last model call, with the app's system
        prompt, and are metered. When the handler called no model there is no call to repeat, so the answer fails: the
        client's messages alone would go out without the app's rules. Leaves the released text in `rec.out_parts`."""
        assert rec.guard is not None
        g = gp.guards.output
        rep = rec.guard["output"] = new_report("output", schema=g.schema is not None)
        guards = rec.guards
        assert guards is not None
        last = guards.last_call

        meter = _Meter(self, rec, rec.pol or RoutePolicy(), repeat=True)

        async def repeat(name: str, reason: str, extra: list[Message]) -> tuple[str, str]:
            assert last is not None
            sent, opts = last
            model = self._sibling(ctx.models[name].model, rec, meter)
            model.output_schema = json_schema(g.schema)  # a fallback model asks for it too
            if opts.get("max_tokens") is None:
                opts = {**opts, "max_tokens": max_tokens}
            rec.model_reason = reason
            try:
                comp = await _MeteredModel(model, meter).complete([*sent, *extra], **opts)
            finally:
                rec.model_reason = None
            return comp.text, comp.finish_reason

        raw = "".join(rec.raw_parts)
        finish = rec.finish_reason
        tr = rec.tr
        retried = fell_back = 0
        with tr._step("epigram.guard.output") as step:
            try:
                while True:
                    before = rep["blocklist"]
                    text = check_complete(g, gp.out_kinds, raw, rep, rec.route, guards.system())
                    if g.schema is not None:
                        obj, err = schema_error(g.schema, text, finish)
                        if err is not None:
                            model = rec.served_by or (rec.resolved.served_by if rec.resolved else None) or spec.options["model"]
                            try:
                                self.metrics.inc("epigram_schema_failures_total", rec.route, model)
                            except Exception:
                                log.exception("metrics failed for %s", rec.request_id)
                            of = g.on_fail
                            if last is None and of.action != "block":
                                log.warning("on_fail of %s has no model call to repeat: the handler made none", rec.route)
                            elif of.action == "retry" and retried < of.retries:
                                retried += 1
                                rep["retries"] = retried
                                raw, finish = await repeat(spec.options["model"], "schema_retry", [
                                    Message(role="assistant", content=raw),
                                    Message(role="user", content=SCHEMA_RETRY.format(error=err))])
                                continue
                            elif of.action == "fallback" and not fell_back and of.model is not None:
                                fell_back = 1
                                rep["retries"] += 1
                                raw, finish = await repeat(of.model, "schema_fallback", [])
                                continue
                            rep["schema"] = "failed"
                            rep["action"] = "block"
                            log.info("schema failed on %s: %s", rec.route, err)
                            raise SchemaFailed()
                        clean = check_json(g, gp.out_kinds, text, rep, rec.route, guards.system(),
                                           counted=rep["blocklist"] - before)
                        if clean != text:  # a string changed: it must still match
                            text = clean
                            obj, err = schema_error(g.schema, text, None)
                            if err is not None:
                                rep["schema"] = "failed"
                                rep["action"] = "block"
                                raise SchemaFailed()
                        rec.schema_output = obj
                    if g.custom:
                        text = (await run_custom(g.custom, [text], ctx, rep, "output", rec.route, g.mode))[0]
                        if rec.schema_output is not None and g.schema is not None:
                            obj, err = schema_error(g.schema, text, None)
                            if err is not None:  # a replacement must still match the schema
                                rep["schema"] = "failed"
                                rep["action"] = "block"
                                raise SchemaFailed()
                            rec.schema_output = obj
                    if rec.schema_output is not None:
                        text = await self._schema_output(rec, gp, text, rep)
                    if gp.out_blocks:
                        out = strings_of(rec.schema_output, []) if rec.schema_output is not None else [text]
                        await guards.output(out)
                    rec.out_parts = [text] if text else []
                    rec.finish_reason = finish
                    return
            finally:
                if step._i >= 0:
                    tr._set(step._i, self._guard_attrs(rep, retries=rep["retries"]))

    async def _schema_output(self, rec: _Rec, gp: GuardPlan, text: str, rep: dict[str, Any]) -> str:
        """Check the `output` object of a schema route: validation can make a text that the JSON answer does not show,
        such as the inside of a pydantic `Json` field. When such a text holds something the checks change, the answer
        is written again from the model, so that the checks see it in `text` too, which is what the cache stores."""
        g, system = gp.guards.output, rec.guards.system() if rec.guards is not None else None
        assert g.schema is not None
        for last in (False, True):
            answer = await JsonAnswer.of(rec.schema_output)
            texts = answer.texts()
            known = set(strings_of(json.loads(text, strict=False), []))
            derived = [i for i, t in enumerate(texts) if t not in known]
            before = [texts[i] for i in derived]
            after = check_strings(g, gp.out_kinds, before, rep, rec.route, system) if before else before
            if after == before:
                break
            if last:  # made by the model class from parts, such as a computed field: `text` does not have it
                answer.put(after, derived)
                break
            text = check_json(g, gp.out_kinds, rec.schema_output.model_dump_json(round_trip=True), rep, rec.route, system)
            obj, err = schema_error(g.schema, text, None)
            if err is not None:
                rep["schema"], rep["action"] = "failed", "block"
                raise SchemaFailed()
            rec.schema_output = obj
        rec.schema_output = answer
        return text

    def _buffered_response(self, rec: _Rec, stream: bool) -> Response:
        """The response of a buffered (checked complete) answer: JSON, or SSE with one delta and `done`. Schema routes
        add `output` (the validated object) to both."""
        text = "".join(rec.out_parts)
        finish = rec.finish_reason or "stop"
        usage = _usage_json(rec.final_usage)  # type: ignore[arg-type]
        extra: dict[str, Any] = {}
        if rec.schema_output is not None:
            extra["output"] = rec.schema_output.model_dump(mode="json")
        if not stream:
            return JSONResponse(
                {"text": text, "finish_reason": finish, "usage": usage, "model": rec.served_by,
                 "cost_usd": rec.cost_usd, "request_id": rec.request_id, **extra},
                headers={REQUEST_ID_HEADER: rec.request_id},
            )
        done = format_event(
            "done", {"finish_reason": finish, "usage": usage, "cost_usd": rec.cost_usd, "request_id": rec.request_id,
                     **extra},
        )
        body = (delta_event(text) if text else b"") + done
        return Response(body, media_type=SSE_MEDIA_TYPE, headers={**SSE_HEADERS, REQUEST_ID_HEADER: rec.request_id})

    async def _predict_output_guards(self, rec: _Rec, gp: GuardPlan, output: Any, ctx: Context) -> Any:
        """Output guards on the texts of a `@predict` answer, nested ones too: links and images, blocklist, PII, then
        custom guards on the texts at the top level, then moderation that blocks. `output` is the `JsonAnswer` of a
        route, changed in place, or any value in the console. Returns the output."""
        assert rec.guard is not None and rec.guards is not None
        g = gp.guards.output
        rep = rec.guard["output"] = new_report("output")
        if not (gp.output_stream or g.custom or gp.out_blocks):
            return output
        texts = strings_of(output, [])
        if not texts:
            return output
        tr = rec.tr
        with tr._step("epigram.guard.output") as step:
            try:
                answer = output if isinstance(output, JsonAnswer) else None
                if gp.output_stream:
                    try:
                        out = await off_loop(is_long(texts), check_strings, g, gp.out_kinds, texts, rep, rec.route,
                                             rec.guards.system())
                    except asyncio.CancelledError:  # a worker thread may still write to `rep`
                        rec.guard["output"] = new_report("output")
                        raise
                    if out != texts:
                        if answer is not None:
                            answer.put(out)
                        else:
                            output = with_strings(output, iter(out))
                if g.custom:
                    if answer is not None:
                        top, shown = answer.top(), answer.texts()
                        before = [shown[i] for i in top]
                    else:
                        names, before = predict_texts(output)
                    if before:
                        new = await run_custom(g.custom, list(before), ctx, rep, "output", rec.route, g.mode)
                        if new != before:
                            if answer is not None:
                                answer.put(new, top)
                            else:
                                output = output.model_copy(update=dict(zip(names, new, strict=True)))
                if gp.out_blocks:
                    await rec.guards.output(strings_of(output, []))
            finally:
                if step._i >= 0:
                    tr._set(step._i, self._guard_attrs(rep))
        return output

    def _guard_finish(self, rec: _Rec) -> None:
        """At the end of a guarded stream: the output report, the hold-back histogram and, when the route has guard
        decorators or the guards acted, an `epigram.guard.output` span."""
        og = rec.og
        if og is None or rec.guard is None:
            return
        rep = rec.guard["output"] = og.report()
        rep["held_max_bytes"] = og.held_max
        gp = rec.guard_plan
        if (gp is not None and gp.guards.decorated) or rep["action"] != "pass":
            tr = rec.tr
            i = tr._begin("epigram.guard.output", max(rec.stream_span, 0),
                          self._guard_attrs(rep, held_max_bytes=og.held_max))
            tr._end(i, "error" if rep["action"] == "block" else None)
        try:
            self.metrics.observe("epigram_guard_holdback_bytes", og.held_max, rec.route)
        except Exception:
            log.exception("metrics failed for %s", rec.request_id)

    # -- exact cache -------------------------------------------
    def _cache_plan(
        self, spec: RouteSpec, chain: list[str], canary: bool = False
    ) -> tuple[CacheOptions, bytes] | None:
        """Options and key digest of a route's @cache (None without one), computed once per route and canary arm
        (the digest covers the chain, so canary answers and the model's answers never replay for each other)."""
        raw = getattr(spec.handler, CACHE_ATTR, None)
        plan: tuple[CacheOptions, bytes] | None = None
        if raw is not None:
            opts = cache_options(raw, spec.kind, self.config)  # F405 problems are refused at discovery
            if opts is not None:
                if self.cache_store is None and isinstance(self.store, SqliteStore):
                    from epigram.storage.cache_sqlite import SqliteCacheStore

                    self.cache_store = SqliteCacheStore(self.store, self.config.cache.max_bytes)
                if self.cache_store is None:
                    log.warning("@cache on %s: no cache store for this metadata store; caching is off", spec.path)
                else:
                    gp = self._guard_plan(spec)  # guard settings are part of the key
                    digest = route_digest(spec.method, spec.path, spec.kind, spec.options, list(chain), self.config,
                                          self.prompts, gp.guards if gp is not None else None)
                    plan = (opts, digest)
        self._caches[(id(spec), canary)] = plan
        return plan

    async def _cache_lookup(
        self, rec: _Rec, plan: tuple[CacheOptions, bytes], principal: Principal | None, request: Any,
        private: bool = False,
    ) -> CachedResponse | None:
        """Look the request up; on a miss remember where to store the response. Never raises (a store failure is a
        miss)."""
        opts, digest = plan
        store = self.cache_store
        assert store is not None
        rec.cache_scope = scope = scope_for(opts, principal.tenant.id if principal is not None else None,
                                            principal is None)
        key = request_key(digest, request, private)
        hit: CachedResponse | None = None
        failed = False
        with rec.tr._step("epigram.cache") as step:
            try:
                hit = await store.get(scope, key)
            except Exception:
                failed = True
                log.exception("cache lookup failed for %s; treated as a miss", rec.request_id)
            if step._i >= 0:
                rec.tr._set(step._i, {"result": "exact" if hit is not None else "miss"})
        if hit is None:  # a hit is recorded by `_hit`, once the request bucket has admitted it
            rec.cache, rec.cache_key, rec.cache_ttl_s = "miss", key, opts.ttl_s
            if rec.scope is not None:
                await rec.scope.missed(store, scope, key, failed)
            try:
                self.metrics.inc("epigram_cache_requests_total", rec.route, "miss")
            except Exception:
                log.exception("metrics failed for %s", rec.request_id)
        return hit

    def _not_cached(self, route: str, why: NotKeyable) -> None:
        if route not in self._uncached:
            self._uncached.add(route)
            log.warning("requests to %s are not cached: the input holds a value the cache key cannot read (%s)", route, why)

    def _hit(self, rec: _Rec, hit: CachedResponse) -> None:
        """Accounting state of a hit: zero usage and cost, the original cost saved."""
        rec.invoked = True
        rec.cache = "exact"
        rec.served_by = hit.model
        rec.final_usage = Usage(tokens_in=0, tokens_out=0)
        rec.cost_usd = 0.0
        rec.saved_usd = hit.cost_usd
        rec.ttft_ms = (time.perf_counter() - rec.t0) * 1000
        try:
            self.metrics.inc("epigram_cache_requests_total", rec.route, "exact")
            self.metrics.inc("epigram_cache_saved_usd_total", rec.route, n=hit.cost_usd)
        except Exception:
            log.exception("metrics failed for %s", rec.request_id)

    def _replay(self, rec: _Rec, hit: CachedResponse, stream: bool) -> Response:
        self._hit(rec, hit)
        rec.finish_reason = hit.finish_reason
        if hit.text:
            rec.out_parts.append(hit.text)
        usage = _usage_json(rec.final_usage)  # type: ignore[arg-type]
        if not stream:
            return JSONResponse(
                {"text": hit.text, "finish_reason": hit.finish_reason, "usage": usage, "model": hit.model,
                 "cost_usd": 0.0, "request_id": rec.request_id},
                headers={REQUEST_ID_HEADER: rec.request_id},
            )
        done = format_event(
            "done", {"finish_reason": hit.finish_reason, "usage": usage, "cost_usd": 0.0, "request_id": rec.request_id}
        )
        body = (delta_event(hit.text) if hit.text else b"") + done
        return Response(body, media_type=SSE_MEDIA_TYPE, headers={**SSE_HEADERS, REQUEST_ID_HEADER: rec.request_id})

    def _replay_predict(self, rec: _Rec, hit: CachedResponse) -> Response:
        self._hit(rec, hit)
        rec.output_value = with_media(hit.output, hit.binary)
        return JSONResponse(
            {"output": hit.output, "usage": {**_usage_json(rec.final_usage), "units": 0.0},  # type: ignore[arg-type]
             "cost_usd": 0.0, "request_id": rec.request_id},
            headers={REQUEST_ID_HEADER: rec.request_id},
        )

    def _cacheable(self, rec: _Rec) -> CachedResponse | None:
        """The value to store for a successful, complete response of a miss, else None."""
        if not rec.complete or rec.error_code is not None or rec.status != 200 or rec.cancelled or rec.final_usage is None:
            return None
        if rec.served_by is None or flagged(rec.guard) or unchecked(rec.guard) or rec.run is not None:
            return None  # an agent run: its tools did something for this request
        u = rec.final_usage
        if rec.predict:
            out = rec.output_value
            if out is None or not hasattr(out, "model_dump"):
                return None
            return CachedResponse(model=rec.served_by, cost_usd=rec.cost_usd, tokens_in=u.tokens_in,
                                  tokens_out=u.tokens_out, units=u.units, output=out.model_dump(mode="json"),
                                  binary=out.binary() if isinstance(out, JsonAnswer) else ())
        finish = rec.finish_reason or "stop"
        if finish not in ("stop", "length"):
            return None
        return CachedResponse(model=rec.served_by, cost_usd=rec.cost_usd, tokens_in=u.tokens_in,
                              tokens_out=u.tokens_out, units=u.units, text="".join(rec.out_parts),
                              finish_reason=finish)

    async def _cache_store_response(self, rec: _Rec) -> None:
        store, key = self.cache_store, rec.cache_key
        if store is None or key is None:
            return
        try:
            value = self._cacheable(rec)
            if value is not None:
                await store.put(rec.cache_scope, key, value, rec.cache_ttl_s)
            if rec.scope is not None:
                rec.scope.stored(rec, value is not None)
        except Exception:
            log.exception("cache store failed for %s", rec.request_id)

    # -- predict routes ----------------------------------------
    async def _predict_body(self, request: Request, input_type: Any, limit: int, rec: _Rec) -> Any:
        media = _media_type(request)
        if input_type is File:
            if not media:
                raise unsupported_media(
                    "send the file as the raw body with its Content-Type, or as a JSON object "
                    '{"data": "<base64>", "media_type": "..."}'
                )
            if media.startswith("multipart/"):
                raise unsupported_media("multipart bodies are not supported; send the raw file or a base64 JSON object")
            raw = await self._read_body(request, limit)
            if _is_json(media):
                return self._parse(raw, File)
            if media_type_of(media) is None:
                raise unsupported_media("the Content-Type is not a valid media type such as image/png")
            return File(data=raw, media_type=media)
        if media and not _is_json(media):
            raise unsupported_media(f"this route takes application/json, not {media}")
        raw = await self._read_body(request, limit)
        rec.large = len(raw) >= THREAD_CHARS
        return self._parse(raw, input_type)

    async def _admit_predict(
        self, request: Request, spec: RouteSpec, rec: _Rec, pol: RoutePolicy, limit: int
    ) -> tuple[Principal | None, Any]:
        principal = await self._identify(request, spec, rec, pol)
        with rec.tr._step("epigram.body"):
            body = await self._predict_body(request, spec.options["input"], limit, rec)
            if not pol.unsafe_client_system:
                refuse_client_system(body, spec.options["input"])
            return principal, body

    async def handle_predict(self, request: Request, spec: RouteSpec, plan: CallPlan) -> Response:
        rec = self._new_rec(request, spec, True)
        rec.predict = True
        name = self._name(spec)
        try:
            pol = self._policy(spec)
            dl = deadline(self.config.policy, pol, anyio.current_time())
            limit = spec.options.get("max_body_bytes") or self.config.server.max_body_bytes
            self._check_length(request, limit)
            principal, body = await self._timed(dl, None, self._admit_predict(request, spec, rec, pol, limit))
            rec.input_value = body
            tenant = principal.tenant if principal is not None else None
            key = principal.key if principal is not None else None
            resolved = rec.resolved = self._pick(spec.options["model"], rec)
            scope = tenant.id if tenant is not None else ("" if principal is not None else "public:")
            resolved.prefix_scope = scope
            self._instrument(resolved, rec)
            ident, profile = rec.limit_id, rec.limit_profile
            assert ident is not None
            tr = rec.tr
            rec.own = resolved.account = _Own(self, rec, pol)
            meter = _Meter(self, rec, pol)
            models = _ModelsView(self.registry, meter, None, scope)
            gp = self._guard_plan(spec)
            guards = rec.guards = RequestGuards(self, rec, gp)
            rec.pol = pol
            ctx = Context(rec.request_id, key, tenant, self.config, models, _Predictor(resolved), trace=tr,  # type: ignore[arg-type]
                          prompts=self.prompts, guards=guards)
            # Order: rate limit, input guards, cache lookup, budget (see handle_ai).
            if pol.unsafe_no_limits:
                tr._skipped("epigram.limits", "unsafe_no_limits")
            else:
                with tr._step("epigram.limits"):
                    await self.limiter.take_request(ident, profile)
            moderated: list[str] = []
            if gp is not None:
                rec.guard_plan = gp
                rec.guard = {"input": None, "output": None, "policy": gp.version}
                if gp.guards.unsafe_no_guard:
                    rec.guard["unsafe_no_guard"] = True
                if gp.input_active and not isinstance(body, File):  # before the cache lookup and budget check
                    body = rec.input_value = await self._timed(dl, ctx, self._input_guards(rec, gp, "predict", body, ctx))
                if gp.guards.input.moderation and not isinstance(body, File):
                    moderated = strings_of(body, [])
            hit: CachedResponse | None = None
            cplan = self._caches.get((id(spec), resolved.canary), _UNSET)
            if cplan is _UNSET:
                cplan = self._cache_plan(spec, resolved.names, resolved.canary)
            if cplan is not None:
                try:
                    creq, private = await off_loop(rec.large, body_identity, body)
                except NotKeyable as exc:
                    self._not_cached(rec.route, exc)
                    if rec.scope is not None:
                        rec.scope.no_key()
                else:
                    hit = await self._cache_lookup(
                        rec, cplan, principal, ["predict", creq, request.path_params], private)
            if hit is not None:
                return self._replay_predict(rec, hit)
            if moderated:
                await self._timed(dl, ctx, self._moderate_input(rec, guards, moderated))
            if pol.unsafe_no_budget:
                tr._skipped("epigram.budget", "unsafe_no_budget")
            else:
                with tr._step("epigram.budget"):
                    worst = chain_worst_usd([self.config.models[n] for n in resolved.names], 0, 0, 0)
                    await self._hold(rec, worst, self._moderation_worst(gp, self.config.policy.max_output_tokens))
            rec.invoked = True
            if moderated:
                guards.watch_input(moderated)
            result = rec.result = await self._call_handler(rec, dl, ctx, plan, request, body)
            answer = await JsonAnswer.of(to_output(result, spec.options["output"], handler=name))
            rec.large = rec.large or answer.large
            if gp is not None:
                await self._timed(dl, ctx, self._predict_output_guards(rec, gp, answer, ctx))
            rec.output_value = answer  # only now: an answer that was not checked is not recorded or stored
            await self._sum_usage(rec)
            usage = rec.final_usage
            assert usage is not None
            self._complete(rec)
            return JSONResponse(
                {
                    "output": answer.data,
                    "usage": {**_usage_json(usage), "units": usage.units},
                    "cost_usd": rec.cost_usd,
                    "request_id": rec.request_id,
                },
                headers={REQUEST_ID_HEADER: rec.request_id},
            )
        except Exception as exc:  # noqa: BLE001  (every failure maps to the error contract)
            err = self._map(rec, exc, name)
            rec.fail(err)
            return error_response(err, rec.request_id)
        except BaseException:
            self._abandoned(rec)
            raise
        finally:
            try:
                if rec.large:
                    rec.recorded = await asyncio.to_thread(self._predict_record, rec)
            except Exception:
                log.exception("event record failed for %s", rec.request_id)
            finally:
                await self._finish(request, rec)

    def _predict_record(self, rec: _Rec) -> tuple[Any, Any, list[File], dict[str, int]]:
        """What the event record keeps of a predict request: input, output, the input's files, and how much personal
        data was redacted, by kind. The output is what the client was sent."""
        mode, media = self.config.storage.log_prompts, self.config.storage.log_media == "meta"
        found: list[File] = []
        if media:
            _files(rec.input_value, found)
        counts: dict[str, int] = {}
        if mode == "off" or (flagged(rec.guard) and not self.config.guard.log_flagged_text):
            return None, None, found, counts
        fn = _keep if mode == "full" else self._redactor(counts)
        return _payload(rec.input_value, fn, media), _payload(rec.output_value, fn, media), found, counts

    async def _embed_response(self, rec: _Rec, result: Any, name: str) -> Response:
        if isinstance(result, dict) and "embeddings" in result:
            result = result["embeddings"]
        if not isinstance(result, list) or not all(isinstance(v, list) for v in result):
            log.error("handler %s returned an unsupported value for @embed: %s", name, type(result).__name__)
            raise HTTPError(500, "internal", "internal error")
        rec.usage = Usage(tokens_in=rec.est_in, tokens_out=0, estimated=True)
        await self._sum_usage(rec)
        return JSONResponse(
            {"embeddings": result, "usage": _usage_json(rec.final_usage)},  # type: ignore[arg-type]
            headers={REQUEST_ID_HEADER: rec.request_id},
        )

    def _absorb(self, rec: _Rec, d: Delta, parts: list[str] | None = None) -> None:
        if d.text:
            if rec.ttft_ms is None:
                rec.ttft_ms = (time.perf_counter() - rec.t0) * 1000
            (rec.out_parts if parts is None else parts).append(d.text)
        if d.finish_reason is not None:
            rec.finish_reason = d.finish_reason
        if d.usage is not None:
            rec.usage = d.usage

    async def _collect(self, rec: _Rec, agen: AsyncIterator[Delta], parts: list[str] | None = None) -> None:
        try:
            async for d in agen:
                self._absorb(rec, d, parts)
        finally:
            with anyio.CancelScope(shield=True):
                await _aclose(agen)

    @staticmethod
    def _interrupted(st: _Stream) -> typing.NoReturn:
        if st.cancelled:
            raise _Disconnected
        st.ctx.mark_cancelled()
        raise request_timeout_error(st.timeout_s)

    async def _wait(self, st: _Stream, pending: _Pending) -> Any:
        """Await the upstream step `pending`. A disconnect raises _Disconnected; the request deadline passing raises
        the 504 `request_timeout` error. Either cancels only this await (the upstream sees CancelledError)."""
        task = st.task
        assert task is not None
        st.waiting = True
        if st.cancelled or st.expired:  # flagged while we were not waiting: cancel at the first suspension
            st.interrupting = True
            task.cancel()
        try:
            item = await pending
        except StopAsyncIteration:
            item = _END
        except asyncio.CancelledError:
            if not st.interrupting:
                raise
            st.interrupting = False
            if task.uncancel() > 0:  # cancelled by someone else as well
                raise
            self._interrupted(st)
        finally:
            st.waiting = False
        if st.interrupting:  # the upstream swallowed the cancellation
            st.interrupting = False
            task.uncancel()
            self._interrupted(st)
        return item

    async def _first(self, upstream: Any, st: _Stream, name: str) -> Delta | None:
        """The first delta (None for an empty stream), read before the response commits to a 200."""
        if st.cancelled or st.expired:
            self._interrupted(st)
        if anyio.current_time() >= st.deadline:
            st.expired = True
            self._interrupted(st)
        st.task = asyncio.current_task()
        item, pending = _poll(upstream)
        if pending is not None:
            item = await self._wait(st, pending)
        return None if item is _END else _delta(item, name)

    async def _watch_disconnect(self, receive: Receive, st: _Stream) -> None:
        """One blocking `receive()` per stream (the body is already read): `http.disconnect` cancels the stream."""
        try:
            while not st.done:
                message = await receive()
                if st.done:
                    return
                if message["type"] == "http.disconnect":
                    st.cancel()
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001  (a broken receive channel means the client is gone)
            st.cancel()

    async def _stream(
        self,
        send: Send,
        raw_headers: list[tuple[bytes, bytes]],
        request: Request,
        rec: _Rec,
        upstream: Any,
        first: Delta | None,
        st: _Stream,
        watcher: asyncio.Task[None],
        name: str,
    ) -> None:
        """Send the SSE body. Deltas that are ready without waiting are coalesced (up to MAX_BATCH events per send);
        when the upstream has to wait, what is buffered is flushed first, so no delta waits for a later one."""
        self.active_streams += 1
        self._streams.add(st)
        st.task = asyncio.current_task()
        parts: list[bytes] = []
        pending_send: _Pending | None = None
        final = b""
        answered = completed = False
        try:
            try:
                await send({"type": "http.response.start", "status": 200, "headers": raw_headers})
                if first is not None:
                    self._absorb(rec, first)
                    if first.text:
                        await send(_body(delta_event(first.text)))  # the first token is never held back
                    elif type(first) is RunDelta:
                        await send(_body(_tool_event(first)))
                    # Hot loop, once per delta: `_poll`, `_start`, `_wait` and `_absorb` are inlined here (same steps).
                    task = st.task
                    assert task is not None
                    out_parts = rec.out_parts
                    next_item = upstream.__anext__
                    og_feed = rec.og.feed if rec.og is not None else None  # output guards
                    while True:
                        if pending_send is not None:
                            ps, pending_send = pending_send, None
                            await ps
                        if st.cancelled or st.expired:
                            self._interrupted(st)
                        if len(parts) >= MAX_BATCH:
                            chunk, parts = b"".join(parts), []
                            await send(_body(chunk))
                        pending: _Pending | None = None
                        try:  # the next upstream item if it is ready without waiting, else a started step
                            it = next_item().__await__()
                            try:
                                item = it.send(None)
                            except StopIteration as stop:
                                item = stop.value
                            else:
                                pending = _Pending(it, item)
                        except StopAsyncIteration:
                            item = _END
                        if pending is not None:
                            send_exc: BaseException | None = None
                            if parts:
                                chunk, parts = b"".join(parts), []
                                try:  # usually completes without suspending; else it finishes at the loop top
                                    sit = send(_body(chunk)).__await__()
                                    try:
                                        pending_send = _Pending(sit, sit.send(None))
                                    except StopIteration:
                                        pass
                                except BaseException as exc:  # noqa: BLE001  (re-raised after the upstream step)
                                    send_exc = exc
                                    st.cancel()
                            try:  # `_wait(st, pending)`, inlined
                                st.waiting = True
                                if st.cancelled or st.expired:  # flagged while not waiting: cancel at the first suspension
                                    st.interrupting = True
                                    task.cancel()
                                try:
                                    item = await pending
                                except StopAsyncIteration:
                                    item = _END
                                except asyncio.CancelledError:
                                    if not st.interrupting:
                                        raise
                                    st.interrupting = False
                                    if task.uncancel() > 0:  # cancelled by someone else as well
                                        raise
                                    self._interrupted(st)
                                finally:
                                    st.waiting = False
                                if st.interrupting:  # the upstream swallowed the cancellation
                                    st.interrupting = False
                                    task.uncancel()
                                    self._interrupted(st)
                            except _Disconnected:
                                if send_exc is not None:
                                    raise send_exc from None
                                raise
                        if item is _END:
                            break
                        if type(item) is Delta:
                            d = item
                        else:
                            d = _delta(item, name)
                            if type(d) is RunDelta:
                                parts.append(_tool_event(d))
                        text = d.text
                        if text and og_feed is not None:
                            text = og_feed(text)  # only what the guards release; raises guard_blocked
                        if text:
                            if rec.ttft_ms is None:
                                rec.ttft_ms = (time.perf_counter() - rec.t0) * 1000
                            out_parts.append(text)
                            parts.append(delta_event(text))
                        if d.finish_reason is not None:
                            rec.finish_reason = d.finish_reason
                        if d.usage is not None:
                            rec.usage = d.usage
                if pending_send is not None:
                    ps, pending_send = pending_send, None
                    await ps
                if rec.og is not None:
                    tail = rec.og.finish()  # the held text, masked; raises guard_blocked
                    if tail:
                        if rec.ttft_ms is None:
                            rec.ttft_ms = (time.perf_counter() - rec.t0) * 1000
                        rec.out_parts.append(tail)
                        parts.append(delta_event(tail))
                await self._sum_usage(rec)
                parts.append(
                    format_event(
                        "done",
                        {
                            "finish_reason": rec.finish_reason or "stop",
                            "usage": _usage_json(rec.final_usage),  # type: ignore[arg-type]
                            "cost_usd": rec.cost_usd,
                            "request_id": rec.request_id,
                            **await self._run_kw(rec),
                        },
                    )
                )
                answered = True
            except (_Disconnected, OSError):
                rec.cancelled = True
                parts = []
            except Exception as exc:  # noqa: BLE001  (every failure maps to the error contract)
                err = self._map(rec, exc, name)
                rec.error_code = err.code
                parts.append(format_event("error", error_body(err.code, err.message, rec.request_id)))
            st.close()
            watcher.cancel()
            final = b"".join(parts)
            if pending_send is not None:
                ps, pending_send = pending_send, None
                await ps
            # done or error event and the end of the body in one send; accounting runs after it (D10)
            await send({"type": "http.response.body", "body": final, "more_body": False})
            completed = True
            if answered:
                self._complete(rec)
            # Let streams woken in the same loop iteration send first; bookkeeping is not on anyone's critical path.
            await asyncio.sleep(0)
        except OSError:
            rec.cancelled = True
        except BaseException:
            if not completed:
                rec.cancelled = True
                st.cancel()
            raise
        finally:
            st.close()
            watcher.cancel()
            if pending_send is not None:
                pending_send.close()
            self._streams.discard(st)
            try:
                with anyio.CancelScope(shield=True):
                    await _aclose(upstream)
                    await self._finish(request, rec)
            finally:
                self.active_streams -= 1

    # -- plain routes --------------------------------------------------
    async def handle_plain(self, request: Request, spec: RouteSpec, plan: CallPlan) -> Response:
        rec = self._new_rec(request, spec, False)
        name = self._name(spec)
        try:
            pol = self._policy(spec)
            dl = deadline(self.config.policy, pol, anyio.current_time())
            self._check_length(request)
            principal, body = await self._timed(dl, None, self._admit(request, spec, rec, pol, self._plain_body_type(plan)))
            assert rec.limit_id is not None
            tr = rec.tr
            if pol.unsafe_no_limits:
                tr._skipped("epigram.limits", "unsafe_no_limits")
            else:
                with tr._step("epigram.limits"):
                    await self.limiter.take_request(rec.limit_id, rec.limit_profile)
            meter = _Meter(self, rec, pol)
            guards = rec.guards = RequestGuards(self, rec)
            rec.pol = pol
            if principal is None:  # unsafe_public: no key, no tenant
                views = _ModelsView(self.registry, meter, None, "public:")
                ctx = Context(rec.request_id, None, None, self.config, views, trace=tr, prompts=self.prompts,
                              guards=guards)
            else:
                scope = principal.tenant.id if principal.tenant is not None else ""
                models = _ModelsView(self.registry, meter, None, scope)
                ctx = Context(rec.request_id, principal.key, principal.tenant, self.config, models, trace=tr,
                              prompts=self.prompts, guards=guards)
            rec.invoked = True
            result = await self._call_handler(rec, dl, ctx, plan, request, body)
            response = self._to_response(result, name)
            if REQUEST_ID_HEADER not in response.headers:
                response.headers[REQUEST_ID_HEADER] = rec.request_id
            rec.status = response.status_code
            return response
        except Exception as exc:  # noqa: BLE001  (every failure maps to the error contract)
            err = self._map(rec, exc, name)
            rec.fail(err)
            return error_response(err, rec.request_id)
        except BaseException:
            self._abandoned(rec)
            raise
        finally:
            await self._finish(request, rec)

    @staticmethod
    def _to_response(result: Any, name: str) -> Response:
        if isinstance(result, Response):
            return result
        try:
            payload = to_jsonable_python(result)
        except Exception as exc:
            log.error("handler %s returned a value that is not JSON-serializable: %s", name, type(result).__name__)
            raise HTTPError(500, "internal", "internal error") from exc
        return JSONResponse(payload)

    # -- accounting and logging (D10: never raises) ----------------------
    @staticmethod
    async def _run_kw(rec: _Rec) -> dict[str, Any]:
        """The `run` field of a response, on a route that returned an agent run."""
        return {} if rec.run is None else {"run": await rec.run.report()}

    @staticmethod
    def _run_header(rec: _Rec) -> dict[str, str]:
        """The id of the agent run that is the response. Empty until the run is saved: when it is first read."""
        run_id = rec.run.id if rec.run is not None else None
        return {} if run_id is None else {RUN_ID_HEADER: run_id}

    async def _sum_usage(self, rec: _Rec) -> None:
        """The usage and cost the client gets, once the answer is complete."""
        if rec.live:  # a stream the handler stopped reading is over
            await self._close_streams(rec)
        self._finalize_usage(rec)

    @staticmethod
    async def _close_streams(rec: _Rec) -> None:
        for stream in list(rec.open_streams):
            await _aclose(stream)

    def _finalize_usage(self, rec: _Rec) -> None:
        """Usage, cost and model of the record: the sum of the calls so far. A handler that called no model has an
        estimate from its answer, at the price of the route's model."""
        if rec.resolved is None:
            return
        if rec.began:
            rec.final_usage = rec.spent or Usage(tokens_in=0, tokens_out=0, estimated=not rec.predict)
            rec.cost_usd = rec.spent_usd
            if rec.served_by is None:
                rec.served_by = rec.answered_by or rec.last_model or rec.resolved.names[0]
            return
        if rec.final_usage is not None:
            return
        if rec.predict:
            rec.final_usage = Usage(tokens_in=0, tokens_out=0)
            return
        served = rec.resolved.names[0]
        cfg: ModelConfig = self.config.models[served]
        usage = rec.usage
        if usage is None or (usage.estimated and usage.tokens_in == 0 and usage.tokens_out == 0):
            out = "".join(rec.raw_parts or rec.out_parts)
            if out or rec.usage is not None:
                usage = Usage(tokens_in=rec.est_in, tokens_out=estimate_text(out, cfg) if out else 0, estimated=True)
            else:
                usage = Usage(tokens_in=0, tokens_out=0, estimated=True)  # nothing was generated
        rec.final_usage = usage
        rec.served_by = served
        rec.cost_usd = usage_cost(cfg, usage)

    async def _finish(self, request: Request, rec: _Rec) -> None:
        if rec.finished:
            return
        rec.finished = True
        with anyio.CancelScope(shield=True):
            # Close the handler's own iterator too: `async for` over it does not close it (upstream stop).
            await _aclose(rec.result)
            # Model streams the handler left open: closing them settles their budget holds now, not at GC.
            await self._close_streams(rec)
            rec.open_streams.clear()
            tr = rec.tr
            if rec.og is not None:
                try:
                    self._guard_finish(rec)
                except Exception:
                    log.exception("guard report failed for %s", rec.request_id)
            if rec.stream_span >= 0:
                tr._end(rec.stream_span, "error" if rec.error_code is not None or rec.cancelled else None)
                tr._base = 0
            ident = rec.limit_id
            if rec.is_ai and (rec.invoked or rec.began) and ident is not None:
                with tr._step("epigram.account"):
                    await self._account(rec, ident, rec.limit_profile)
            elif rec.is_ai and ident is not None and rec.token_estimate:
                await self._safe(self.limiter.correct_tokens(ident, rec.limit_profile, rec.token_estimate, 0))
            if (held := rec.budget_held + rec.call_held) and ident is not None:  # not settled by _account: release it
                rec.budget_held = rec.call_held = 0.0
                await self._safe(self.budgets.settle(ident, held, 0.0))
            rec.end = time.perf_counter()
            if rec.guards is not None and rec.guards.pending:  # a check that only observes is still running
                task = asyncio.create_task(self._finish_late(rec))
                self._late.add(task)
                task.add_done_callback(self._late.discard)
            else:
                if rec.cache_key is not None:
                    await self._cache_store_response(rec)
                self._write_record(rec)
            try:
                self._count_errors(rec)
            except Exception:
                log.exception("metrics failed for %s", rec.request_id)
            try:
                self.metrics.observe_request(rec.route, rec.status, time.perf_counter() - rec.t0)
            except Exception:
                log.exception("metrics failed for %s", rec.request_id)
            try:
                await di.run_cleanups(request)
            except Exception:
                log.exception("request-scoped cleanup failed for %s", rec.request_id)
            if rec.scope is not None:
                rec.scope.leave()

    async def _finish_late(self, rec: _Rec) -> None:
        """The end of a request whose observing classifier outlasted the answer: wait for it, then store the answer and
        write the record, which so has every check. Cancelled by `drain`, it still writes the record."""
        assert rec.guards is not None
        done = False
        try:
            output = strings_of(rec.output_value, []) if rec.predict else ["".join(rec.out_parts)]
            await rec.guards.settle(output)
            done = True
        except Exception:
            log.exception("guard checks failed for %s", rec.request_id)
        finally:
            with anyio.CancelScope(shield=True):
                if done and rec.cache_key is not None:
                    await self._cache_store_response(rec)
                self._write_record(rec)

    def _write_record(self, rec: _Rec) -> None:
        self._count_guards(rec)
        try:
            self.sink.write(self._event_record(rec))
        except Exception:
            log.exception("event record failed for %s", rec.request_id)
        if rec.scope is not None:  # every guard has decided by now
            bad = flagged(rec.guard) or (rec.guards is not None and rec.guards.flagged)
            out = (rec.guard or {}).get("output")
            if rec.raw_parts and not rec.out_parts:  # checked as a whole, and the checks did not end: see `out_parts`
                rec.scope.unchecked = (out or {}).get("schema") != "failed"
            elif rec.predict:  # the checks began and did not end: see `output_value`
                rec.scope.unchecked = out is not None and rec.output_value is None
            rec.scope.close(bad and not self.config.guard.log_flagged_text)

    async def _safe(self, aw: Any) -> None:
        try:
            await aw
        except Exception:
            log.exception("accounting step failed")

    async def _account(self, rec: _Rec, key_id: str, profile: str) -> None:
        rec.accounted = True  # from here on a call of a background task settles itself
        if rec.own is not None:
            await rec.own.flush()
        nothing = rec.error_code is not None and rec.usage is None and not (rec.out_parts or rec.raw_parts)
        usage: Usage | None = None
        if rec.began:  # every call is charged; the record gets their sum
            if rec.spent is not None or not nothing:
                self._finalize_usage(rec)
        elif not nothing:  # no model was called: the answer itself, or a cache hit
            try:
                self._finalize_usage(rec)
                usage = rec.final_usage if rec.served_by is not None else None
            except Exception:
                log.exception("usage finalization failed for %s", rec.request_id)
        estimate, rec.token_estimate = rec.token_estimate, 0
        if estimate:  # refunded when it was not used
            actual = usage.tokens_in + usage.tokens_out if usage is not None else 0
            await self._safe(self.limiter.correct_tokens(key_id, profile, estimate, actual))
        held, rec.budget_held, rec.call_held = rec.budget_held + rec.call_held, 0.0, 0.0
        cost = rec.cost_usd if usage is not None else 0.0
        if held or cost:  # release the hold and record the real cost in one step, also with unsafe_no_budget
            await self._safe(self.budgets.settle(key_id, held, cost))
        if usage is not None:
            assert rec.served_by is not None
            more = {**_key_source_kw(rec.resolved), **_units_kw(usage), **_cache_kw(rec)}
            await self._book(rec, rec.served_by, usage, cost, more)

    async def _book(self, rec: _Rec, model: str, usage: Usage, cost: float, more: dict[str, Any]) -> None:
        """The usage row of a key (or of a public route) and the token and cost metrics."""
        if rec.persist_usage:
            today = datetime.now(UTC).date()
            await self._safe(
                self.store.add_usage(
                    rec.limit_id, today, model, rec.route, 1, usage.tokens_in, usage.tokens_out, cost, **more,  # type: ignore[arg-type]
                )
            )
        try:
            self.metrics.add_tokens(model, usage.tokens_in, usage.tokens_out)
            self.metrics.add_cost(model, cost)
        except Exception:
            log.exception("metrics failed for %s", rec.request_id)

    def _count_errors(self, rec: _Rec) -> None:
        code = rec.error_code
        if code is not None:
            self.metrics.inc("epigram_errors_total", rec.route, code)
            if code in POLICY_CODES:
                self.metrics.inc("epigram_policy_rejections_total", rec.route, code)

    def _redactor(self, counts: dict[str, int]) -> Callable[[str], str | None]:
        """`log_prompts = "redacted"`: PII-redact one string (the `[pii] detectors`), adding the counts by kind. A
        string the scanner cannot handle (over 16 MiB) is dropped, never stored raw."""
        kinds = self._pii_kinds

        def redact(text: str) -> str | None:
            if not text:
                return text
            try:
                out, found = pii.redact(text, kinds)
            except Exception as exc:  # noqa: BLE001  (never store unredacted text)
                log.warning("PII redaction failed (%s); text not stored", type(exc).__name__)
                return None
            for k, n in found.items():
                counts[k] = counts.get(k, 0) + n
            return out

        return redact

    def stored_run_text(self) -> Callable[[Any], Any] | None:
        """What stays of the text and JSON values of an agent run that is over, per `log_prompts` (decision A39): None
        when everything does, else a function that masks a value like the event log, or deletes it (`off`)."""
        mode = self.config.storage.log_prompts
        if mode == "full":
            return None
        if mode == "off":
            return _drop
        fn = self._redactor({})
        return lambda value: _payload(value, fn, False)

    @staticmethod
    def _text(value: Any, fn: Callable[[str], str | None]) -> Any:
        if isinstance(value, str):
            return fn(value)
        if isinstance(value, Message):
            return {"role": value.role, "content": fn(value.content)}
        if isinstance(value, list):
            return [Pipeline._text(v, fn) for v in value]
        return value

    def _event_record(self, rec: _Rec) -> dict[str, Any]:
        p = rec.principal
        out: dict[str, Any] = {
            "request_id": rec.request_id,
            "ts": rec.ts_ms,
            "tenant_id": p.tenant.id if p else None,
            "key_id": p.key.id if p else None,
            "route": rec.route,
            "method": rec.method,
            "status": rec.status,
            "error_code": rec.error_code,
            "latency_ms": round(((rec.end or time.perf_counter()) - rec.t0) * 1000, 3),
        }
        # log_prompts: "full" stores raw text, "redacted" stores PII-redacted text with counts by kind (no
        # values), "off" stores none. Custom span attributes and error messages follow the same setting.
        # A request a guard flagged stores no text at all, unless [guard] log_flagged_text is on.
        mode = self.config.storage.log_prompts
        bad = flagged(rec.guard)
        if bad:
            assert rec.guard is not None
            rec.guard["flagged"] = True
        hide = bad and not self.config.guard.log_flagged_text
        counts: dict[str, int] = {}
        fn: Callable[[str], str | None]
        if hide:
            fn = _drop
        elif mode == "full":
            fn = _keep
        elif mode == "redacted":
            fn = self._redactor(counts)
        else:
            fn = _drop
        if rec.is_ai:
            u = rec.final_usage
            out.update(
                {
                    "model": rec.served_by,
                    "ttft_ms": round(rec.ttft_ms, 3) if rec.ttft_ms is not None else None,
                    "tokens_in": u.tokens_in if u else 0,
                    "tokens_out": u.tokens_out if u else 0,
                    "tokens_cached": u.tokens_cached if u else 0,
                    "cost_usd": rec.cost_usd,
                    "finish_reason": rec.finish_reason,
                    "cancelled": rec.cancelled,
                    "key_source": _key_source(rec.resolved) if rec.served_by is not None else None,
                    "cache": rec.cache,
                }
            )
            if rec.cache == "exact":
                out["saved_usd"] = rec.saved_usd
            if rec.prompt is not None:
                out["prompt"] = rec.prompt
            if rec.canary:
                out["canary"] = True
            if rec.predict:
                out["units"] = u.units if u else 0.0
                media = self.config.storage.log_media == "meta"
                given, answer, found, redacted = rec.recorded or self._predict_record(rec)
                if mode != "off" and not hide:
                    out["input"], out["output"] = given, answer
                    for k, n in redacted.items():
                        counts[k] = counts.get(k, 0) + n
                if media:
                    out["media"] = [_media_meta(f) for f in found]
            elif mode != "off" and not hide:
                out["input"] = self._text(rec.input_text, fn)
                out["output"] = fn("".join(rec.out_parts))
        if rec.guard is not None:  # a plain route has one when its handler used ctx.untrusted
            out["guard"] = rec.guard
        failed = rec.error_code is not None or rec.status >= 400 or rec.cancelled
        tr = rec.tr
        out["trace"] = tr.record(fn, "error" if failed else "ok")
        if tr.dropped:
            try:
                self.metrics.inc("epigram_trace_spans_dropped_total", n=tr.dropped)
            except Exception:
                log.exception("metrics failed for %s", rec.request_id)
        if mode == "redacted":
            out["pii"] = counts
            try:
                for kind, n in counts.items():
                    self.metrics.inc("epigram_pii_redactions_total", kind, n=n)
            except Exception:
                log.exception("metrics failed for %s", rec.request_id)
        return out

    # -- drain -----------------------------------------------------
    async def drain(self, timeout_s: float) -> int:
        """Wait up to `timeout_s` for active streams and late guard checks to finish, then cancel the rest. Returns how
        many streams were cancelled."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while (self.active_streams or self._late) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        remaining = list(self._streams)
        for st in remaining:
            st.cancel()
        grace = time.monotonic() + 1.0
        while self.active_streams and time.monotonic() < grace:
            await asyncio.sleep(0.01)
        late = list(self._late)
        for task in late:
            task.cancel()
        if late:
            await asyncio.wait(late, timeout=1.0)
        return len(remaining)


def _payload(value: Any, fn: Callable[[str], str | None], media: bool, depth: int = 0) -> Any:
    """A predict input or output as stored in the record: every string through `fn` (`log_prompts`), a `File` as its
    meta (`log_media = "meta"`) or None (`"off"`), never bytes; a tensor as its dtype and shape."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _number(value, fn)
    if isinstance(value, str):
        return fn(value)
    if depth > 32:
        return None
    if isinstance(value, File):
        return _media_meta(value) if media else None
    if isinstance(value, Tensor):
        return {"dtype": value.dtype, "shape": list(value.shape)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, JsonAnswer):
        return value.recorded(lambda data: _payload(data, fn, media, depth))
    if isinstance(value, BaseModel):
        value = dict(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = fn(str(k))
            if key is not None:
                out[key] = _payload(v, fn, media, depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        return [_payload(v, fn, media, depth + 1) for v in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _payload(getattr(value, f.name), fn, media, depth + 1) for f in fields(value)}
    try:
        plain = to_jsonable_python(value)
    except Exception:  # noqa: BLE001  (an unknown value is dropped, never stored raw)
        return None
    return _payload(plain, fn, media, depth + 1) if plain is not value else None


def _number(value: float, fn: Callable[[str], str | None]) -> Any:
    """A number whose digits `fn` would change, such as a card number, is stored as the changed text. Numbers of fewer
    than 9 digits, and with a fraction, are not looked at."""
    if not 1e8 <= abs(value) < 1e40 or value != int(value):
        return value
    digits = str(abs(int(value)))
    text = fn(digits)
    return value if text == digits else text


def _files(value: Any, out: list[File], depth: int = 0) -> None:
    """Every `File` inside a predict input (top level, model fields, lists and dicts)."""
    if isinstance(value, File):
        out.append(value)
    elif depth > 32 or value is None or isinstance(value, (str, bytes, int, float, bool)):
        return
    elif isinstance(value, BaseModel):
        for v in dict(value).values():
            _files(v, out, depth + 1)
    elif isinstance(value, Mapping):
        for v in value.values():
            _files(v, out, depth + 1)
    elif isinstance(value, (list, tuple, deque)):
        for v in value:
            _files(v, out, depth + 1)
    elif is_dataclass(value) and not isinstance(value, (type, Tensor)):
        for f in fields(value):
            _files(getattr(value, f.name), out, depth + 1)


def _keep(text: str) -> str:
    return text


def _drop(text: Any) -> None:
    return None


async def _aclose(agen: Any) -> None:
    closer = getattr(agen, "aclose", None)
    if closer is None:
        return
    with contextlib.suppress(Exception):
        await closer()
