"""`GET /requests/{id}`: one timeline of everything a request, an agent run or a job did.

The steps come from the event log (the request, its guard checks and spans), the dev recorder (model calls, errors, log
lines, why the cache missed), the run store and the job store, and are put in the order in which they happened.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.storage import events_dir
from epigram.studio.api._agent_text import request_text, secret_filter
from epigram.studio.api._common import Endpoint
from epigram.studio.api._recorder import read, relative, state
from epigram.studio.api.logs import _guard_hits, _read_log

if TYPE_CHECKING:
    from epigram.app import Epigram

OPEN_CALLS = ("waiting", "unknown")
# What the page of an agent run shows of its steps (`without_text`).
RUN_STEPS = {
    "model": ("model", "attempt", "reason", "outcome", "status", "dur_ms", "tokens_in", "tokens_out", "cost_usd", "run_id",
              "finish_reason", "missing"),
    "tool": ("tool", "outcome", "dur_ms"),
    "error": ("type", "where", "file", "line", "fingerprint"),
    "log": ("level", "logger", "file", "line"),
    "decision": ("tool", "status", "by", "waits"),
}


def routes(app: Epigram) -> list[Endpoint]:
    async def api_request(request: Request) -> Response:
        t = await timeline(app, request.path_params["id"])
        # what "Copy for agent" copies; a run has a page of its own, and a job has no request to repeat
        agent = request_text(t, secret_filter(app)) if t["about"]["kind"] == "request" else None
        return JSONResponse({**t, "agent": agent})

    return [
        Endpoint("GET", "/requests/{id}", api_request),
    ]


async def timeline(app: Epigram, id: str) -> dict[str, Any]:
    """`about`: what `id` is. `steps`: what happened, oldest first, each with `at_ms` since the start and the `owner` it
    belongs to. `text`: how the text of the steps was stored. `again`: the body that repeats the request."""
    if app.sink is not None:
        await app.sink.flush()
    found = await read(app, "timeline", None, id)
    if found is None:
        found = await asyncio.to_thread(_from_log, app, id)
    about = await _about(app, id)
    records = {r["request_id"]: r for r in found["records"]}
    if about["kind"] == "request" and not (records or found["events"] or found["started"]):
        raise HTTPError(404, "not_found", "nothing is stored about this request any more")
    started = [s | await _about(app, s["id"], s["kind"], s["name"]) for s in found["started"]]
    steps = [step for r in found["records"] for step in _ends(r)]
    steps += _events(found["events"], records)
    steps += [{"kind": "started", "ts": s["ts"], "owner": s["started_by"], **{k: s[k] for k in ("id", "name", "state")},
               "what": s["kind"]} for s in started]
    for run in [id, *(s["id"] for s in started if s["kind"] == "run")] if app.runs is not None else []:
        steps += [_decision(c, run) for c in await app.runs.store.calls(run) if c.decided_at or c.status in OPEN_CALLS]
    for s in steps:
        s["ts"], s["rank"] = _order(s, records)
    steps.sort(key=lambda s: (s["ts"] is None, s["ts"] or 0, s.pop("rank")))
    _tool_texts(steps)
    start = min([s["ts"] for s in steps if s["ts"] is not None], default=None)
    for s in steps:
        s["at_ms"] = None if s["ts"] is None else round(s["ts"] - start, 3)
    record = records.get(id)
    route = _route(app, record)
    return {
        "id": id, "about": about, "ts": start, "record": record, "route": route,
        "started_by": await _about(app, found["started_by"]) if found["started_by"] else None,
        "started": started, "steps": steps, "text": _text_state(record, steps), "recorder": await state(app),
        "recorded": any(e["kind"] != "span" for e in found["events"]), "again": _again(record, route),
    }


def _from_log(app: Epigram, id: str) -> dict[str, Any]:
    """Without a recorder: the event record and its spans."""
    from epigram.observe.dev_recorder import with_spans

    records, _, _ = _read_log(events_dir(app.config), None, None, None, id)
    return {"started_by": None, "started": [], "records": records, "events": with_spans(records, [])}


async def _about(app: Epigram, id: str, kind: str = "", name: str | None = None) -> dict[str, Any]:
    """What an id stands for, with the state that it has now."""
    if app.runs is not None and kind in ("", "run") and (run := await app.runs.store.get(None, id)) is not None:
        return {"id": id, "kind": "run", "name": run.route, "state": run.state}
    if app.store is not None and kind in ("", "job"):
        row = await app.store.run(lambda conn: conn.execute("SELECT name, state FROM jobs WHERE id = ?", (id,)).fetchone())
        if row is not None:
            return {"id": id, "kind": "job", "name": row["name"], "state": row["state"]}
    return {"id": id, "kind": kind or "request", "name": name, "state": None}


# ------------------------------------------------------------------ steps


def _ends(r: dict[str, Any]) -> list[dict[str, Any]]:
    """What an event record tells about the start, the guards, the cache and the end of its request."""
    owner, end = r["request_id"], r["ts"] + r["latency_ms"]
    if hits := _guard_hits(r.get("guard")):
        r["guard_hits"] = hits
    out: list[dict[str, Any]] = [
        {"kind": "in", "ts": r["ts"], "owner": owner, "method": r["method"], "route": r["route"], "input": r.get("input")},
        {"kind": "out", "ts": end, "owner": owner, "dur_ms": r["latency_ms"], "output": r.get("output"),
         **{k: r.get(k) for k in ("status", "error_code", "finish_reason", "cancelled", "cache", "saved_usd")}},
    ]
    for side in ("input", "output"):
        checks = ((r.get("guard") or {}).get(side) or {}).get("checks") or []
        found = [h for h in hits if h["side"] == side]
        if checks or found:
            # the checks of an answer end with it, also when they asked a model again
            out.append({"kind": "guard", "ts": r["ts"] if side == "input" else end, "owner": owner, "side": side, "hits": found,
                        "passed": [c for c in checks if c.get("action") == "pass"],
                        "dur_ms": round(sum(c["ms"] for c in checks if "ms" in c), 3) if any("ms" in c for c in checks) else None})
    return out


def _events(events: list[dict[str, Any]], records: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    misses = {e["request_id"]: e for e in events if e["kind"] == "cache"}
    looked = {e["request_id"] for e in events if e["kind"] == "span" and e["name"] == "epigram.cache"}
    for e in events:
        step = {k: v for k, v in e.items() if k not in ("request_id", "route")} | {"owner": e["request_id"]}
        if e["kind"] == "cache":
            if e["request_id"] in looked:
                continue  # the span has the time
        elif e["kind"] == "span":
            name, attrs = e["name"], e["attrs"]
            if name in ("epigram.request", "epigram.guard.input", "epigram.guard.output"):
                continue  # `_ends` has them
            if name == "epigram.cache":
                miss = misses.get(e["request_id"])
                step |= {"kind": "cache", "result": attrs.get("result"),
                         "saved_usd": records[e["request_id"]].get("saved_usd"),
                         **{k: miss[k] for k in ("reason", "stored", "not_stored") if miss is not None}}
            elif name == "epigram.tool":
                step |= {"kind": "tool", "tool": attrs.get("tool"), "outcome": attrs.get("outcome")}
            elif name == "epigram.model":  # the recorder has no entry for it
                step |= {"kind": "model", "missing": True, **{k: attrs.get(k) for k in ("model", "attempt", "reason", "outcome")}}
        elif e["kind"] == "model":
            whole = e["output"] if e["call"] == "predict" else e["answer"]
            step["unchecked"] = e["text"] in ("redacted", "full") and e["outcome"] == "ok" and whole is None
        out.append(step)
    return out


def _decision(c: Any, run_id: str) -> dict[str, Any]:
    at = datetime.fromisoformat(c.decided_at).timestamp() * 1000 if c.decided_at else None
    return {"kind": "decision", "ts": at, "owner": run_id, "tool": c.tool, "status": c.status, "by": c.decided_by,
            "waits": c.status in OPEN_CALLS}


def _order(s: dict[str, Any], records: dict[str, dict[str, Any]]) -> tuple[float | None, int]:
    """The time of a step, None for a decision that is still open, and its place among steps of the same time. A record
    keeps its start in whole milliseconds, so its end can seem to come up to one too early."""
    r = records.get(s["owner"])
    if r is None or s["ts"] is None:
        return s["ts"], 1
    end = r["ts"] + r["latency_ms"]
    first = s["kind"] == "in" or (s["kind"] == "guard" and s["side"] == "input")
    rank = 0 if first else {"guard": 2, "out": 3}.get(s["kind"], 1)
    return (min(s["ts"], end) if s["ts"] < end + 1 else s["ts"]), rank


def without_text(steps: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    """The steps of one agent run with names, numbers and places only: no message, argument, result or log text."""
    out = []
    for s in steps:
        if s["kind"] in RUN_STEPS and s.get("run_id") in (None, run_id) and (s["kind"] != "decision" or s["owner"] == run_id):
            out.append({k: s.get(k) for k in ("kind", "ts", "at_ms", "owner", *RUN_STEPS[s["kind"]])})
            if s["kind"] == "model":
                out[-1]["asked"] = [c["tool"] for c in s.get("tool_calls") or ()]
    return out


def _tool_texts(steps: list[dict[str, Any]]) -> None:
    """Gives a tool call its arguments, from the answer that asked for it, and its result, from the next prompt."""
    asked: list[dict[str, Any]] = []
    ran: list[dict[str, Any]] = []
    for s in steps:
        if s["kind"] == "model" and not s.get("missing"):
            results = {r["id"]: r for m in s["messages"][-1:] for r in m.get("results", ())}
            for tool in ran:
                if (r := results.get(tool.get("call"))) is not None:
                    tool["result"], tool["failed"] = r["content"], r["error"]
            ran, asked = [], [{**c} for c in s["tool_calls"]] or asked
        elif s["kind"] == "tool":
            call = next((c for c in asked if c["tool"] == s["tool"]), None)
            if call is not None:
                asked.remove(call)
                s["call"], s["arguments"] = call["id"], call["arguments"]
                ran.append(s)


# ------------------------------------------------------------------ the request itself


def _route(app: Epigram, record: dict[str, Any] | None) -> dict[str, Any] | None:
    from epigram.runtime.policy import _line

    if record is None:
        return None
    spec = next((s for s in app.routes if s.path == record["route"] and s.method.upper() == record["method"]), None)
    if spec is None:
        return None
    return {"method": record["method"], "path": spec.path, "kind": spec.kind, "file": relative(app, spec.file),
            "line": _line(spec.handler)}


def _text_state(record: dict[str, Any] | None, steps: list[dict[str, Any]]) -> str | None:
    """How the text was stored: `flagged` (a guard flagged the request, so none was kept), or the `log_prompts` of that
    time. None when nothing with text was stored."""
    if record is not None and "input" in record:
        return "redacted" if "pii" in record else "full"
    if record is not None and (record.get("guard") or {}).get("flagged"):
        return "flagged"
    found = {s["text"] for s in steps if s.get("text")}
    return next((m for m in ("flagged", "off", "redacted", "full") if m in found), None)


def _again(record: dict[str, Any] | None, route: dict[str, Any] | None) -> dict[str, Any] | None:
    """`body`: what to send to repeat the request. `why`: why there is none. `masked`: personal data in it was replaced."""
    if record is None:
        return None
    given = record.get("input")
    masked = any(f"<{kind.upper()}>" in str(given) for kind, n in (record.get("pii") or {}).items() if n)
    if route is None:
        return {"body": None, "why": "no_route", "masked": False}
    if route["kind"] == "plain":  # nobody stores the body of a plain route
        return {"body": None, "why": "plain", "masked": False}
    if given is None:
        return {"body": None, "why": "no_text", "masked": False}
    if record.get("media"):
        return {"body": None, "why": "file", "masked": False}
    key = {"chat": "messages", "generate": "prompt", "embed": "input"}.get(route["kind"])
    return {"body": given if key is None else {key: given}, "why": None, "masked": masked}
