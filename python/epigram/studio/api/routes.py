"""`GET /routes`: the routes of the app, with what the Playground needs to call them. `GET /routes/detail`: how one route
is set up, from the same functions that serve it and that `epigram doctor` prints."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram

RUN_KINDS = ("chat", "generate")  # the kinds of route where `ctx.model.run` works


def routes(app: Epigram) -> list[Endpoint]:
    def rows() -> list[dict[str, Any]]:
        return [_row(app, spec) for spec in sorted(app.routes, key=lambda s: (s.path, s.method))]

    async def api_routes(request: Request) -> Response:
        return JSONResponse({"routes": await asyncio.to_thread(rows)})

    async def api_routes_detail(request: Request) -> Response:
        method, path = (request.query_params.get("method") or "").lower(), request.query_params.get("path") or ""
        spec = next((s for s in app.routes if s.path == path and s.method == method), None)
        if spec is None:
            raise HTTPError(404, "not_found", f"no route {method.upper()} {path}")
        return JSONResponse(await asyncio.to_thread(_detail, app, spec))

    return [
        Endpoint("GET", "/routes", api_routes),
        Endpoint("GET", "/routes/detail", api_routes_detail),
    ]


def rel(app: Epigram, file: Path) -> str:
    try:
        return file.resolve().relative_to(app.root.resolve()).as_posix()
    except ValueError:
        return str(file)


def _row(app: Epigram, spec: Any) -> dict[str, Any]:
    from epigram.runtime.policy import _line, route_policy

    models: list[str] = []
    if spec.kind != "plain" and app.registry is not None:
        models = list(app.registry.get(spec.options["model"]).names)
    elif spec.kind != "plain":
        models = [spec.options["model"]]
    row: dict[str, Any] = {
        "method": spec.method.upper(), "path": spec.path, "kind": spec.kind, "models": models,
        "file": rel(app, spec.file), "line": _line(spec.handler), "prompt": spec.options.get("prompt"),
        "tools": [{"name": n, "writes": app.tools[n].writes} for n in offered_tools(app, spec)],
        "cache": _cache(app, spec) is not None, "unsafe": route_policy(spec).options,
    }
    if spec.kind == "predict":
        row.update(_predict_forms(spec))
    return row


def offered_tools(app: Epigram, spec: Any) -> list[str]:
    """The tools that the file of a chat or generate route names in `ctx.model.run(..., tools=[...])`. Read from the
    source, because the names are an argument of the call: tools that the code picks in another way are not found."""
    if spec.kind not in RUN_KINDS or not app.tools:
        return []
    try:
        tree = ast.parse(spec.file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []
    lists = {t.id: node.value for node in tree.body if isinstance(node, ast.Assign) for t in node.targets
             if isinstance(t, ast.Name)}
    found: list[str] = []
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "run"):
            continue
        for kw in call.keywords:
            value = lists.get(kw.value.id) if isinstance(kw.value, ast.Name) else kw.value
            if kw.arg == "tools" and isinstance(value, ast.List | ast.Tuple):
                found += [e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return [n for n in dict.fromkeys(found) if n in app.tools]


def _cache(app: Epigram, spec: Any) -> dict[str, Any] | None:
    from epigram.decorators import CACHE_ATTR
    from epigram.runtime.cache import cache_options

    opts = cache_options(getattr(spec.handler, CACHE_ATTR, None), spec.kind, app.config)
    return None if opts is None else {"ttl_s": opts.ttl_s, "per_tenant": opts.per_tenant}


def _detail(app: Epigram, spec: Any) -> dict[str, Any]:
    from epigram.cli.cmd_doctor import guard_entry, guard_text

    guards = guard_entry(spec, app.config)
    status = app.registry.status() if app.registry is not None else {}
    row = _row(app, spec)
    return {
        **row,
        "handler": getattr(spec.handler, "__name__", ""),
        "models": [{"name": n, "provider": app.config.models[n].provider, "loaded": status.get(n, {}).get("loaded", False),
                    "error": status.get(n, {}).get("error")} for n in row["models"]],
        "limits": _limits(app, spec),
        "guards": None if guards is None else {side: guard_text(guards[side]).split("; ") for side in ("input", "output")},
        "cache": _cache(app, spec),
        "notes": _notes(app, spec),
    }


def _limits(app: Epigram, spec: Any) -> dict[str, Any]:
    """What a request on this route may use. None: the check does not apply to the route, or the route opts out."""
    from epigram.runtime.policy import route_policy

    pol, policy, options = route_policy(spec), app.config.policy, spec.options
    ai, text = spec.kind != "plain", spec.kind in RUN_KINDS
    own = options.get("max_tokens") if text else None
    default = app.config.models[options["model"]].max_tokens if text else None
    profile = None if pol.unsafe_no_limits else app.config.limits.get("default")
    return {
        "auth": not pol.unsafe_public,
        "timeout_s": None if pol.unsafe_no_timeout else policy.request_timeout_s,
        "max_body_bytes": options.get("max_body_bytes") or app.config.server.max_body_bytes,
        "max_input_tokens": policy.max_input_tokens if ai and spec.kind != "predict" else None,
        "max_tokens": min(own or default, policy.max_output_tokens) if text else None,
        "temperature": options.get("temperature"),
        "budget": not pol.unsafe_no_budget,
        "requests_per_min": profile.requests_per_min if profile else None,
        "tokens_per_min": profile.tokens_per_min if profile and ai else None,
    }


def _notes(app: Epigram, spec: Any) -> list[dict[str, Any]]:
    """What is unusual about the route: opt-outs, guards weaker than the default, a shared cache, a buffered stream."""
    from epigram.conventions.guards import guard_warnings
    from epigram.ledger import route_weakenings
    from epigram.runtime.policy import opt_outs

    out = [{"code": "F801", "text": f"{o.option}=True turns off: {o.bypasses}"} for o in opt_outs([spec])]
    out += [{"code": None, "text": f"@{option} is weaker than the default: {what}"}
            for option, what in route_weakenings(spec.handler, app.config)]
    cache = _cache(app, spec)
    if cache is not None and not cache["per_tenant"]:
        out.append({"code": "F804", "text": "@cache(per_tenant=False): one tenant can get an answer made for another"})
    route = f"route {spec.method.upper()} {spec.path}: "
    return out + [{"code": d.code, "text": d.message.removeprefix(route)}
                  for d in guard_warnings([spec], app.root, app.config)]


def _predict_forms(spec: Any) -> dict[str, Any]:
    """What the Playground needs to build a form for a `@predict` route: `input_kind` ("file" when the whole body is
    a file, else "json"), `input_schema` (the input's JSON Schema, `$defs` kept inside it), the route's
    `max_body_bytes` and the output schema. A schema that cannot be generated is left out (the form falls back to a
    raw JSON editor)."""
    from epigram.types import File

    in_type, out_type = spec.options.get("input"), spec.options.get("output")
    out: dict[str, Any] = {"input_kind": "file" if in_type is File else "json", "max_body_bytes":
                           spec.options.get("max_body_bytes")}
    for key, typ in (("input_schema", None if in_type is File else in_type), ("output_schema", out_type)):
        if typ is None:
            continue
        try:
            out[key] = typ.model_json_schema()
        except Exception:  # noqa: BLE001  (an unusual field type: no form, raw JSON still works)
            out[key] = None
    return out
