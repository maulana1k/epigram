"""`/prompts`: prompt versions as on disk, the difference between two, and the text of one with values filled in.
Read-only: nothing here calls a model or writes a file."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError, StartupError
from epigram.studio.api._body import read_body
from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram


class Render(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    values: dict[str, str] = {}


def routes(app: Epigram) -> list[Endpoint]:
    async def api_prompts(request: Request) -> Response:
        """Prompt versions as on disk now (re-read on each call: `prompts/` is not watched), with each version's text,
        record status and the routes that select it. Prompt files are project-authored."""
        from epigram.cli import cmd_prompts

        def build() -> list[dict[str, Any]]:
            reg = cmd_prompts.registry(app.root)
            rec = cmd_prompts.recorded(app.config)
            return [cmd_prompts.entry(p, rec, text=True) for p in reg]

        try:
            rows = await asyncio.to_thread(build)
        except StartupError as exc:
            raise HTTPError(422, "invalid_request", str(exc)) from None
        used: dict[str, list[str]] = {}
        for spec in sorted(app.routes, key=lambda s: (s.path, s.method)):
            ref = (spec.options or {}).get("prompt")
            if ref:
                used.setdefault(ref, []).append(f"{spec.method.upper()} {spec.path}")
        for r in rows:
            r["routes"] = used.get(r["ref"], [])
        return JSONResponse({"prompts": rows})

    async def api_prompts_diff(request: Request) -> Response:
        from epigram.cli import cmd_prompts
        from epigram.cli._common import CliError

        old, new = request.query_params.get("old") or "", request.query_params.get("new") or ""
        if not old or not new:
            raise HTTPError(422, "invalid_request", "old and new are required, for example old=support@v3&new=support@v4")
        try:
            return JSONResponse(await asyncio.to_thread(cmd_prompts.diff, app.root, old, new))
        except CliError as exc:
            raise HTTPError(404, "not_found", str(exc)) from None
        except StartupError as exc:
            raise HTTPError(422, "invalid_request", str(exc)) from None

    async def api_prompts_render(request: Request) -> Response:
        """The text a handler gets from `ctx.prompt(...).render(**values)`, and its size for the prompt's model."""
        from epigram.cli import cmd_prompts
        from epigram.cli._common import CliError

        body = await read_body(app, request, Render)
        try:
            prompt = await asyncio.to_thread(lambda: cmd_prompts.find(cmd_prompts.registry(app.root), body.ref))
        except CliError as exc:
            raise HTTPError(404, "not_found", str(exc)) from None
        except StartupError as exc:
            raise HTTPError(422, "invalid_request", str(exc)) from None
        try:
            text = prompt.render(**body.values)
        except (TypeError, ValueError) as exc:
            raise HTTPError(422, "invalid_request", str(exc)) from None
        return JSONResponse({"ref": prompt.ref, "text": text, "chars": len(text), **_tokens(app, prompt, text)})

    return [
        Endpoint("GET", "/prompts", api_prompts),
        Endpoint("GET", "/prompts/diff", api_prompts_diff),
        Endpoint("POST", "/prompts/render", api_prompts_render),
    ]


def _tokens(app: Epigram, prompt: Any, text: str) -> dict[str, Any]:
    """The tokens of `text` as one message to the prompt's model, or else to the model of the first route that uses the
    prompt. `exact`: a loaded local model counted them. Without a model there is no count."""
    from epigram.types import Message

    using = [s.options["model"] for s in app.routes if s.kind != "plain" and s.options.get("prompt") == prompt.ref]
    name = next((n for n in [prompt.model, *using] if n in app.config.models), None)
    if name is None or app.registry is None:
        return {"tokens": None, "model": None, "exact": False}
    exact = app.config.models[name].provider == "local" and bool(app.registry.status()[name]["loaded"])
    return {"tokens": app.registry.get(name).estimate_tokens([Message(role="user", content=text)]), "model": name,
            "exact": exact}
