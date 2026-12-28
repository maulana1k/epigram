"""Routes table and OpenAPI 3.1 document from the discovered routes.

Nothing here starts the app, opens storage or loads a model: routes are discovered and handlers are planned the
same way startup does, then described. Output is deterministic (paths and methods are sorted).

    routes_table(root_or_app) -> [{"method", "path", "kind", "model", "file", "handler"}, ...]
    openapi_document(root_or_app) -> dict   # OpenAPI 3.1.0
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from epigram.config import Config, load_config
from epigram.conventions.di import Container
from epigram.conventions.discovery import RouteSpec, discover
from epigram.errors import StartupError
from epigram.runtime.policy import route_policy
from epigram.types import Chat, EmbedRequest, File, Generate

OPENAPI_VERSION = "3.1.0"
BEARER = "bearer"
_REF = "#/components/schemas/{model}"
_BODY_TYPES: dict[str, type[BaseModel]] = {"chat": Chat, "generate": Generate, "embed": EmbedRequest}

# HTTP contract: code -> (status, description)
_ERRORS: dict[str, tuple[int, str]] = {
    "unauthorized": (401, "Missing, unknown or revoked API key."),
    "forbidden": (403, "The key's scope does not allow this endpoint."),
    "provider_key_missing": (403, "The model needs the tenant's own provider key (`key_source`) and none is stored."),
    "budget_exceeded": (402, "The key's spend budget is used up."),
    "input_too_large": (413, "More messages or input tokens than the `[policy]` limits allow."),
    "unsupported_media_type": (415, "The request's `Content-Type` is not accepted by this route."),
    "not_found": (404, "No such resource for the key's tenant."),
    "run_conflict": (409, ("The call is decided already, its status is not the one that was sent, or the time to "
                     "decide on it is over.")),
    "invalid_request": (422, "The request body or a path parameter is invalid."),
    "guard_blocked": (422, "A guard refused the input or the answer; the message never says what matched."),
    "schema_failed": (422, "The answer did not match the route's output schema (routes with `guard.output(schema=...)`)."),
    "rate_limited": (429, "Rate limit hit; wait `Retry-After` seconds."),
    "internal": (500, "Unexpected server error."),
    "upstream_unavailable": (503, "No model in the fallback chain is available."),
    "guard_unavailable": (503, "A guard could not check the request, so it was refused; try again later."),
    "timeout": (504, "The upstream model timed out."),
    "request_timeout": (504, "The request ran longer than `request_timeout_s`."),
}
_PLAIN_ERRORS = ("unauthorized", "forbidden", "invalid_request", "rate_limited", "internal", "request_timeout")
_AI_ERRORS = ("unauthorized", "forbidden", "provider_key_missing", "budget_exceeded", "input_too_large",
              "invalid_request", "rate_limited", "internal", "upstream_unavailable", "timeout", "request_timeout")
_PREDICT_ERRORS = ("unauthorized", "forbidden", "provider_key_missing", "budget_exceeded", "unsupported_media_type",
                   "input_too_large", "invalid_request", "rate_limited", "internal", "upstream_unavailable", "timeout",
                   "request_timeout")
_GUARD_ERRORS = ("guard_blocked", "guard_unavailable")  # @chat, @generate and @predict routes have guards
_RUN_ERRORS = ("unauthorized", "not_found", "invalid_request", "rate_limited", "internal", "upstream_unavailable",
               "request_timeout")
_DECIDE_ERRORS = (*_RUN_ERRORS, "forbidden", "run_conflict")
_RUN_ERROR_TEXT = {
    "forbidden": "The key lacks the `approve` scope, or it is the key that started the run.",
    "not_found": "No such run, or no such call in it, for the key's tenant.",
    "upstream_unavailable": "The server is shutting down.",
}
FILE_SCHEMA = "File"


class _Described:
    """One route with what the OpenAPI builder needs."""

    def __init__(self, spec: RouteSpec, body: type[BaseModel] | None, returns: type[BaseModel] | None,
                 params: dict[str, str]):
        self.spec, self.body, self.returns, self.params = spec, body, returns, params


def _specs_and_container(source: Any, config: Config | None) -> tuple[list[RouteSpec], Container, Path]:
    """Route specs, a container with the services registered, and the project root, for a project root
    (path) or an `Epigram` app (duck-typed: has `container` and `config`). An `Epigram` app is assembled (discovery
    and handler planning, no storage, no models) when it is not yet."""
    if hasattr(source, "container") and hasattr(source, "config"):
        source.asgi()
        return list(source.routes), source.container, Path(source.root)
    root = Path(source).resolve()
    cfg = config if config is not None else load_config(root, None)
    manifest = discover(root)
    container = Container(cfg)
    for svc in manifest.services:
        container.register(svc)
    return list(manifest.routes), container, root


def _describe(specs: list[RouteSpec], container: Container) -> list[_Described]:
    from epigram.app import path_params
    from epigram.conventions.di import _to_int

    out: list[_Described] = []
    for spec in sorted(specs, key=lambda s: (s.path, s.method)):
        names = path_params(spec.path)
        plan = container.plan_handler(spec.handler, names, spec.file)
        try:
            hints = typing.get_type_hints(spec.handler)
        except Exception:  # noqa: BLE001  (plan_handler already accepted the annotations)
            hints = {}
        body = None
        params: dict[str, str] = {}
        for step in plan.steps:
            if step.kind == "body":
                body = hints.get(step.name)
            elif step.kind == "path":
                params[step.name] = "integer" if step.arg is _to_int else "string"
        ret = hints.get("return")
        returns = ret if isinstance(ret, type) and issubclass(ret, BaseModel) else None
        if spec.kind == "predict":  # the decorator's types are the contract
            body, returns = spec.options.get("input", body), spec.options.get("output", returns)
        out.append(_Described(spec, body, returns, params))
    return out


def _rel(file: Path, root: Path) -> str:
    try:
        return file.resolve().relative_to(root).as_posix()
    except ValueError:
        return file.as_posix()


def routes_table(source: Any, *, config: Config | None = None) -> list[dict[str, Any]]:
    """One dict per route, sorted by path then method. `source` is a project root or an `Epigram` app."""
    specs, _, root = _specs_and_container(source, config)
    return route_rows(specs, root)


def route_rows(specs: list[RouteSpec], root: Path) -> list[dict[str, Any]]:
    return [
        {
            "method": s.method.upper(),
            "path": s.path,
            "kind": s.kind,
            "model": s.options.get("model") if s.kind != "plain" else None,
            "file": _rel(s.file, root),
            "handler": getattr(s.handler, "__name__", repr(s.handler)),
        }
        for s in sorted(specs, key=lambda s: (s.path, s.method))
    ]


# -- OpenAPI ---------------------------------------------------------------------------------------------------
def _run_components() -> dict[str, Any]:
    """Agent runs: the answer of `/runs`, the `run` field of a response and the SSE `tool` event."""
    from epigram.runtime.runs_http import Decision
    from epigram.storage.runs_sqlite import RunState

    state = {"type": "string", "enum": list(typing.get_args(RunState))}
    reason = {"type": ["string", "null"], "description": "Why the run stopped, failed or expired."}
    calls = {"type": "array", "items": {"$ref": "#/components/schemas/AgentRunCall"},
             "description": "The calls a person has to decide on. Empty once the run is over."}
    run = {
        "run_id": {"type": "string"},
        "state": state,
        "reason": reason,
        "text": {"type": ["string", "null"],
                 "description": "The answer of a completed run, as `[storage] log_prompts` keeps it: null with `off`, "
                 "except for a run that ended after its request, as long as the server runs."},
        "calls": calls,
        "steps": {"type": "integer"},
        "cost_usd": {"type": "number", "description": "Cost of the whole run so far."},
        "created_at": {"type": "string"},
        "updated_at": {"type": "string"},
        "finished_at": {"type": ["string", "null"]},
    }
    report = {"id": {"type": "string"}, "state": state, "reason": reason, "calls": calls}
    call = {
        "id": {"type": "string"},
        "tool": {"type": "string"},
        "arguments": {"type": "object", "description": "What the tool will get."},
        "status": {"type": "string", "enum": ["waiting", "unknown"],
                   "description": "`unknown`: a change that was cut off."},
    }
    event = {
        "id": {"type": "string"},
        "tool": {"type": "string"},
        "status": {"type": "string", "enum": ["started", "waiting", "done", "failed", "unknown"]},
    }
    decision = Decision.model_json_schema()
    decision["properties"]["status"]["description"] = "The status of the call that the person saw."
    return {
        "AgentRun": {"type": "object", "required": list(run), "properties": run},
        "AgentRunCall": {"type": "object", "required": list(call), "properties": call},
        "AgentRunDecision": decision,
        "AgentRunReport": {"type": "object", "required": list(report), "properties": report},
        "SseTool": {"type": "object", "required": list(event), "properties": event},
    }


def _components() -> dict[str, Any]:
    error = {
        "type": "object",
        "required": ["error"],
        "properties": {
            "error": {
                "type": "object",
                "required": ["code", "message", "request_id"],
                "properties": {
                    "code": {"type": "string", "enum": [c for c in _ERRORS]},
                    "message": {"type": "string"},
                    "request_id": {"type": "string"},
                },
            }
        },
    }
    usage = {
        "type": "object",
        "required": ["tokens_in", "tokens_out", "tokens_cached", "estimated"],
        "properties": {
            "tokens_in": {"type": "integer"},
            "tokens_out": {"type": "integer"},
            "tokens_cached": {"type": "integer"},
            "estimated": {"type": "boolean"},
        },
    }
    predict_usage = {
        "allOf": [{"$ref": "#/components/schemas/Usage"}],
        "required": ["units"],
        "properties": {"units": {"type": "number", "description": "Billable units (images, pages, ...); 0 when none."}},
    }
    file = {
        "type": "object",
        "required": ["data", "media_type"],
        "properties": {
            "data": {"type": "string", "contentEncoding": "base64"},
            "media_type": {"type": "string", "minLength": 1},
            "name": {"type": ["string", "null"]},
        },
        "additionalProperties": False,
        "description": "A media input as base64 inside JSON. As a whole request body it may instead be sent raw.",
    }
    finish = {"type": "string", "enum": ["stop", "length", "content_filter", "error"]}
    return {
        "Error": error,
        "Usage": usage,
        "PredictUsage": predict_usage,
        FILE_SCHEMA: file,
        "Completion": {
            "type": "object",
            "required": ["text", "finish_reason", "usage", "model", "cost_usd", "request_id"],
            "properties": {
                "text": {"type": "string"},
                "finish_reason": finish,
                "usage": {"$ref": "#/components/schemas/Usage"},
                "model": {"type": "string"},
                "cost_usd": {"type": "number"},
                "request_id": {"type": "string"},
            },
        },
        "EmbedResponse": {
            "type": "object",
            "required": ["embeddings", "usage"],
            "properties": {
                "embeddings": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                "usage": {"$ref": "#/components/schemas/Usage"},
            },
        },
        "SseDelta": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
        "SseDone": {
            "type": "object",
            "required": ["finish_reason", "usage", "cost_usd", "request_id"],
            "properties": {
                "finish_reason": finish,
                "usage": {"$ref": "#/components/schemas/Usage"},
                "cost_usd": {"type": "number"},
                "request_id": {"type": "string"},
            },
        },
        **_run_components(),
    }


class _Schemas:
    """Collects pydantic models into components/schemas, resolving name clashes with the module path."""

    def __init__(self, base: dict[str, Any]):
        self.items = dict(base)
        self.owner: dict[str, type] = {}

    def ref(self, model: type[BaseModel]) -> dict[str, Any]:
        if model is File:
            return {"$ref": f"#/components/schemas/{FILE_SCHEMA}"}
        schema = model.model_json_schema(ref_template=_REF)
        defs = schema.pop("$defs", {})
        name = model.__name__
        if name in self.items and self.owner.get(name) is not model and self.items[name] != schema:
            name = f"{model.__module__}.{model.__name__}".replace(".", "_")
        self.items[name] = schema
        self.owner[name] = model
        for dname, dschema in defs.items():
            self.items.setdefault(dname, dschema)
        return {"$ref": f"#/components/schemas/{name}"}


def _err_responses(codes: tuple[str, ...], text: Mapping[str, str] | None = None) -> dict[str, Any]:
    """One response per status. `text` replaces the general description of a code."""
    out: dict[str, Any] = {}
    for code in sorted(codes, key=lambda c: _ERRORS[c][0]):
        status, desc = _ERRORS[code]
        desc = (text or {}).get(code, desc)
        if str(status) in out:  # several codes share one status (403): one response lists them all
            out[str(status)]["description"] += f" Or `{code}`. {desc}"
            continue
        resp: dict[str, Any] = {
            "description": f"`{code}`. {desc}",
            "headers": {"X-Request-Id": {"$ref": "#/components/headers/XRequestId"}},
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
        }
        if code == "rate_limited":
            resp["headers"]["Retry-After"] = {
                "description": "Seconds to wait before retrying.",
                "schema": {"type": "integer"},
            }
        out[str(status)] = resp
    return out


def _can_run(spec: RouteSpec, container: Container, tools: Collection[str]) -> bool:
    """Whether the handler may return `ctx.model.run`: the app has tools and `RunHost.for_request` does not refuse the
    route. Whether it does return one is known only when it is called."""
    if not tools or spec.kind not in ("chat", "generate") or route_policy(spec).unsafe_public:
        return False
    from epigram.runtime.guards import GuardPlan

    plan = GuardPlan.for_route(spec, container.config)
    return plan is None or not plan.buffered


def _with_run(name: str) -> dict[str, Any]:
    return {
        "allOf": [{"$ref": f"#/components/schemas/{name}"}],
        "properties": {"run": {"$ref": "#/components/schemas/AgentRunReport"}},
        "description": "`run` is there when the handler returned `ctx.model.run`.",
    }


def _operation(d: _Described, schemas: _Schemas, root: Path, runs: bool = False) -> dict[str, Any]:
    spec = d.spec
    handler = spec.handler
    doc = (inspect.getdoc(handler) or "").strip().splitlines()
    op: dict[str, Any] = {
        "operationId": _operation_id(spec),
        "summary": doc[0] if doc else getattr(handler, "__name__", "handler"),
        "x-epigram-kind": spec.kind,
        "x-epigram-file": _rel(spec.file, root),
        "security": [{BEARER: []}],
    }
    if route_policy(spec).unsafe_public:
        op["security"] = []  # the route opts out of authentication, so it must not advertise the bearer scheme
    if spec.kind != "plain":
        op["x-epigram-model"] = spec.options.get("model")
    if d.params:
        op["parameters"] = [
            {"name": n, "in": "path", "required": True, "schema": {"type": t}} for n, t in sorted(d.params.items())
        ]
    ok_header = {"X-Request-Id": {"$ref": "#/components/headers/XRequestId"}}
    if spec.kind == "plain":
        if d.body is not None:
            op["requestBody"] = {
                "required": True,
                "content": {"application/json": {"schema": schemas.ref(d.body)}},
            }
        ok_schema = schemas.ref(d.returns) if d.returns is not None else {}
        responses: dict[str, Any] = {
            "200": {"description": "Success.", "headers": ok_header,
                    "content": {"application/json": {"schema": ok_schema}}}
        }
        responses.update(_err_responses(_PLAIN_ERRORS))
    elif spec.kind == "predict":
        responses = _predict_parts(op, d, schemas, ok_header)
    else:
        op["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": schemas.ref(_BODY_TYPES[spec.kind])}},
        }
        if spec.kind == "embed":
            responses = {
                "200": {"description": "Embeddings, one vector per input.", "headers": ok_header,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/EmbedResponse"}}}}
            }
        else:
            events = {
                "delta": {"$ref": "#/components/schemas/SseDelta"},
                "done": {"$ref": "#/components/schemas/SseDone"},
                "error": {"$ref": "#/components/schemas/Error"},
            }
            completion: dict[str, Any] = {"$ref": "#/components/schemas/Completion"}
            if runs:
                events |= {"tool": {"$ref": "#/components/schemas/SseTool"}, "done": _with_run("SseDone")}
                completion = _with_run("Completion")
                ok_header = ok_header | {"X-Epigram-Run-Id": {
                    "description": "The id of the agent run, when the handler returned `ctx.model.run`.",
                    "schema": {"type": "string"}}}
            responses = {
                "200": {
                    "description": "With `stream: true` (the default) a `text/event-stream`; with `stream: false` "
                    "one JSON completion.",
                    "headers": ok_header,
                    "content": {
                        "text/event-stream": {
                            "schema": {"type": "string"},
                            "x-epigram-events": events,
                        },
                        "application/json": {"schema": completion},
                    },
                }
            }
        guarded = (*_GUARD_ERRORS, "schema_failed") if spec.kind != "embed" else ()
        responses.update(_err_responses(_AI_ERRORS + guarded))
    op["responses"] = dict(sorted(responses.items()))
    return op


def _predict_parts(op: dict[str, Any], d: _Described, schemas: _Schemas, ok_header: dict[str, Any]) -> dict[str, Any]:
    """Request body and responses of a `@predict` route."""
    spec = d.spec
    in_type, out_type = d.body, d.returns
    limit = spec.options.get("max_body_bytes")
    if in_type is File:
        op["x-epigram-input"] = "file"
        op["requestBody"] = {
            "required": True,
            "description": "The file as the raw body with its `Content-Type` (any media type except `multipart/*`, "
            "which is a 415), or a JSON object with the file as base64.",
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
                "image/*": {"schema": {"type": "string", "format": "binary"}},
                "audio/*": {"schema": {"type": "string", "format": "binary"}},
                "video/*": {"schema": {"type": "string", "format": "binary"}},
                "application/json": {"schema": schemas.ref(File)},
            },
        }
    else:
        op["x-epigram-input"] = "json"
        op["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": schemas.ref(in_type) if in_type is not None else {}}},
        }
    if limit:
        op["x-epigram-max-body-bytes"] = limit
    out = schemas.ref(out_type) if out_type is not None else {}
    envelope = {
        "type": "object",
        "required": ["output", "usage", "cost_usd", "request_id"],
        "properties": {
            "output": out,
            "usage": {"$ref": "#/components/schemas/PredictUsage"},
            "cost_usd": {"type": "number"},
            "request_id": {"type": "string"},
        },
    }
    responses: dict[str, Any] = {
        "200": {"description": "The prediction: the route's output, usage (with `units`), cost and request id.",
                "headers": ok_header, "content": {"application/json": {"schema": envelope}}}
    }
    responses.update(_err_responses(_PREDICT_ERRORS + _GUARD_ERRORS))
    return responses


def _operation_id(spec: RouteSpec) -> str:
    slug = "".join(c if c.isalnum() else "_" for c in spec.path).strip("_") or "root"
    return f"{spec.method}_{slug}"


def _run_paths() -> dict[str, Any]:
    """The `/runs` endpoints. Every app serves them, also one without tools."""
    def op(name: str, summary: str, codes: tuple[str, ...]) -> dict[str, Any]:
        return {
            "operationId": name, "summary": summary, "security": [{BEARER: []}],
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": dict(sorted({
                "200": {"description": "The run.", "headers": {"X-Request-Id": {"$ref": "#/components/headers/XRequestId"}},
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/AgentRun"}}}},
                **_err_responses(codes, _RUN_ERROR_TEXT)}.items())),
        }

    body = {"required": True,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/AgentRunDecision"}}}}
    return {
        "/runs/{id}": {"get": op("get_runs__id", "Read an agent run (any scope).", _RUN_ERRORS)},
        "/runs/{id}/approve": {"post": {
            **op("post_runs__id__approve", "Approve a call of an agent run (approve or admin scope).", _DECIDE_ERRORS),
            "requestBody": body}},
        "/runs/{id}/reject": {"post": {
            **op("post_runs__id__reject", "Reject a call of an agent run (approve or admin scope).", _DECIDE_ERRORS),
            "requestBody": body}},
    }


def _builtin_paths() -> dict[str, Any]:
    plain_ok = {"description": "OK.", "headers": {"X-Request-Id": {"$ref": "#/components/headers/XRequestId"}}}
    return {
        "/healthz": {"get": {
            "operationId": "get_healthz", "summary": "Liveness probe (public).", "security": [],
            "responses": {"200": {**plain_ok, "content": {"application/json": {"schema": {
                "type": "object", "properties": {"status": {"type": "string", "enum": ["ok"]}}}}}}},
        }},
        "/readyz": {"get": {
            "operationId": "get_readyz", "summary": "Readiness probe (public).", "security": [],
            "responses": {
                "200": {**plain_ok, "content": {"application/json": {"schema": {
                    "type": "object", "properties": {"status": {"type": "string", "enum": ["ready"]}}}}}},
                "503": {"description": "Not ready.", "content": {"application/json": {"schema": {
                    "type": "object",
                    "properties": {"status": {"type": "string", "enum": ["not_ready"]},
                                   "reasons": {"type": "array", "items": {"type": "string"}}}}}}},
            },
        }},
        "/metrics": {"get": {
            "operationId": "get_metrics", "summary": "Prometheus metrics (admin scope).",
            "security": [{BEARER: []}],
            "responses": {"200": {"description": "Prometheus text format.",
                                  "content": {"text/plain": {"schema": {"type": "string"}}}},
                          **_err_responses(("unauthorized", "forbidden"))},
        }},
        **_run_paths(),
    }


def openapi_document(source: Any, *, config: Config | None = None) -> dict[str, Any]:
    """OpenAPI 3.1 document for the routes of `source` (a project root or an `Epigram` app)."""
    specs, container, root = _specs_and_container(source, config)
    if hasattr(source, "tools"):
        return document_from(specs, container, root, source.tools)
    from epigram.conventions.tools import discover_tools

    return document_from(specs, container, root, discover_tools(root, container))


def document_from(specs: list[RouteSpec], container: Container, root: Path,
                  tools: Collection[str] = ()) -> dict[str, Any]:
    """The document for already discovered `specs` and tool names (used by `Epigram` while it builds, before `asgi()` returns)."""
    described = _describe(specs, container)
    schemas = _Schemas(_components())
    for kind, model in _BODY_TYPES.items():
        if any(d.spec.kind == kind for d in described):
            schemas.ref(model)
    paths: dict[str, Any] = {}
    for d in described:
        paths.setdefault(d.spec.path, {})[d.spec.method] = _operation(
            d, schemas, root, _can_run(d.spec, container, tools))
    for path, item in _builtin_paths().items():
        if path in paths:
            raise StartupError(f"route {path} is reserved for a built-in endpoint")
        paths[path] = item
    return {
        "openapi": OPENAPI_VERSION,
        "info": {"title": root.name or "epigram app", "version": "0.0.0"},
        "paths": dict(sorted(paths.items())),
        "components": {
            "schemas": dict(sorted(schemas.items.items())),
            "headers": {"XRequestId": {"description": "Request id, also in logs.", "schema": {"type": "string"}}},
            "securitySchemes": {BEARER: {
                "type": "http", "scheme": "bearer",
                "description": "epigram API key: `Authorization: Bearer <key>`. `/metrics` needs an admin key.",
            }},
        },
        "security": [{BEARER: []}],
    }
