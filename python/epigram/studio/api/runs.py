"""`/runs`: agent runs, what waits for a person, and the decision (A35, A38)."""

from __future__ import annotations

import asyncio
import json
import unicodedata
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.studio.api._common import Endpoint, tenant_names
from epigram.studio.api.requests import timeline, without_text

if TYPE_CHECKING:
    from epigram.app import Epigram

RUNS_LIMIT = 100  # agent runs listed on the Runs page: those that wait for a person first


def routes(app: Epigram) -> list[Endpoint]:
    def _run_host():
        if app.runs is None:
            raise HTTPError(503, "upstream_unavailable", "agent runs are not available: the server is starting or shutting down")
        return app.runs

    async def _run_detail(run_id: str) -> dict[str, Any]:
        from epigram.runtime.runs_http import run_body

        host = _run_host()
        body = await run_body(host, None, run_id)
        record = await host.store.get(None, run_id)
        if record is None:  # deleted between the two reads
            raise HTTPError(404, "not_found", f"no run {run_id!r}")
        names = await asyncio.to_thread(tenant_names, app.config)
        # `body` wins: the run may end between the two reads, and its state must be the one its text was read with.
        return {**_run_json(record, names), **body, "calls": [_call_json(c) for c in await host.store.calls(run_id)]}

    async def api_runs(request: Request) -> Response:
        """The runs that wait for a person, then the newest. `open_tools` names the tools that wait."""
        host = _run_host()
        records = await host.store.recent(RUNS_LIMIT)
        names = await asyncio.to_thread(tenant_names, app.config)
        rows = []
        for r in records:
            waits = r.state in ("waiting_approval", "needs_review")
            calls = await host.store.calls(r.id) if waits else []
            rows.append({**_run_json(r, names), "open_tools": [c.tool for c in calls if c.status in ("waiting", "unknown")]})
        return JSONResponse({"runs": rows, "tools": sorted(app.tools), "limit": RUNS_LIMIT})

    async def api_runs_get(request: Request) -> Response:
        return JSONResponse(await _run_detail(request.path_params["run_id"]))

    async def api_runs_steps(request: Request) -> Response:
        """What the run did, step by step, without any text. `request`: the request that started it, whose own timeline
        has the texts. Tools that ran before the run paused are in the record of that request."""
        run_id = request.path_params["run_id"]
        if await _run_host().store.get(None, run_id) is None:
            raise HTTPError(404, "not_found", f"no run {run_id!r}")
        found = await timeline(app, run_id)
        parent = found["started_by"]
        if parent is not None:
            found = await timeline(app, parent["id"])
        return JSONResponse({"steps": without_text(found["steps"], run_id), "request": parent, "recorded": found["recorded"]})

    def api_runs_decide(approve: bool):
        async def handler(request: Request) -> Response:
            from epigram.runtime.runs_http import Decision, decide

            host, pipeline = _run_host(), app._require_pipeline()
            run_id = request.path_params["run_id"]
            decision = pipeline._parse(await pipeline._read_body(request), Decision)
            await decide(host, None, run_id, decision, approve, "studio")
            return JSONResponse(await _run_detail(run_id))

        return handler

    return [
        Endpoint("GET", "/runs", api_runs),
        Endpoint("GET", "/runs/{run_id}", api_runs_get),
        Endpoint("GET", "/runs/{run_id}/steps", api_runs_steps),
        Endpoint("POST", "/runs/{run_id}/approve", api_runs_decide(True)),
        Endpoint("POST", "/runs/{run_id}/reject", api_runs_decide(False)),
    ]


def _run_json(r: Any, names: dict[str, str]) -> dict[str, Any]:
    """What the Runs page shows of a run. The history, which holds what the user and the tools said, is left out."""
    return {
        "run_id": r.id, "tenant": names.get(r.tenant_id, r.tenant_id), "route": r.route, "model": r.model,
        "state": r.state, "reason": r.reason, "steps": r.steps, "max_steps": r.max_steps, "cost_usd": r.cost_usd,
        "max_cost_usd": r.max_cost_usd, "created_at": r.created_at, "updated_at": r.updated_at,
        "finished_at": r.finished_at, "expires_at": r.expires_at,
    }


def _call_json(c: Any) -> dict[str, Any]:
    """One tool call. What the tool returned is left out. `left_unknown`: it was cut off, and a person chose not to run
    it again, so nobody knows whether it happened; its status is `rejected`, like that of a call that never ran."""
    from epigram.storage.runs_sqlite import REVIEWED

    return {
        "id": c.id, "step": c.step, "tool": c.tool, "writes": c.writes, "arguments": _arguments_text(c.arguments),
        "status": c.status, "decided_by": c.decided_by, "decided_at": c.decided_at,
        "left_unknown": c.status == "rejected" and c.result == REVIEWED,
    }


def _arguments_text(raw: str) -> str:
    """The arguments of a call as indented JSON text. It is text and not JSON because a browser rounds large numbers,
    and a person must approve the number the tool gets. Characters that cannot be seen, or that change the direction of
    the text around them, are shown as their `\\uXXXX` escape. Text that is not JSON is shown as the model wrote it."""
    try:
        text = json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
    except (ValueError, RecursionError):
        text = raw

    def shown(ch: str) -> str:
        if ch in " \n" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"):
            return ch
        return "".join(f"\\u{int.from_bytes(pair, 'big'):04x}" for pair in _utf16_units(ch))

    return "".join(map(shown, text))


def _utf16_units(ch: str) -> list[bytes]:
    raw = ch.encode("utf-16-be", "surrogatepass")
    return [raw[i : i + 2] for i in range(0, len(raw), 2)]
