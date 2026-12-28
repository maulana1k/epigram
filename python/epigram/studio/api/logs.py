"""`GET /logs`: request records from the event log, with one row per guard check that found something. Logs, Overview,
Usage and the Playground read it; one request in full is `GET /requests/{id}`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram import _core
from epigram.errors import CoreError, HTTPError
from epigram.storage import events_dir
from epigram.storage.eventlog import EV_REQUEST
from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram

LOG_LIMIT = 200  # records returned for the first call and per poll
# What a guard hit may carry from an entry of the record's `checks` list. Nothing else is passed on.
CHECK_FIELDS = ("check", "mode", "action", "rules", "score", "version", "ms", "counts", "source")


def routes(app: Epigram) -> list[Endpoint]:
    async def api_logs(request: Request) -> Response:
        after = _parse_cursor(request.query_params.get("after"))
        route = request.query_params.get("route") or None
        raw_status = request.query_params.get("status")
        try:
            status = int(raw_status) if raw_status else None
        except ValueError:
            raise HTTPError(422, "invalid_request", "status must be an integer") from None
        failed = request.query_params.get("failed") == "1"
        request_id = request.query_params.get("request_id") or None  # the Playground looks up served-by with it
        text = request.query_params.get("q") or None
        if app.sink is not None:
            await app.sink.flush()
        records, last, counts = await asyncio.to_thread(
            _read_log, events_dir(app.config), after, route, status, request_id, text, failed)
        cursor = f"{last[0]}:{last[1]}" if last else (request.query_params.get("after") or "")
        return JSONResponse({"records": records, "cursor": cursor, **counts})

    return [
        Endpoint("GET", "/logs", api_logs),
    ]


def _read_log(directory: Path, after: tuple[int, int] | None, route: str | None, status: int | None,
              request_id: str | None = None, search: str | None = None, failed: bool = False):
    """Records after `after` (segment, offset) matching the filters, the cursor of the last record scanned, and counts.
    `search` is looked for in the route, the ids, the model, the error code and the stored text. `failed` keeps the
    requests that failed or were refused.

    The counts are `matched` and, of those, `failed`. With no cursor they cover the whole log and the records are the last
    LOG_LIMIT matches. With one they cover the records returned, so a client adds them up. Each record carries its own `cursor`.
    """
    none = {"matched": 0, "failed": 0}
    if not directory.exists():
        return [], None, none
    try:
        reader = _core.EventLogReader.open(str(directory), after[0] if after else 0)
    except CoreError:
        return [], None, none
    out: list[dict[str, Any]] = []
    last: tuple[int, int] | None = None
    while True:
        try:
            for type_, text, seg, off in reader:
                if after is not None and (seg, off) <= after:
                    continue
                last = (seg, off)
                if type_ != EV_REQUEST:
                    continue
                try:
                    rec = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if route and rec.get("route") != route:
                    continue
                if status is not None and rec.get("status") != status:
                    continue
                if failed and not _failed(rec):
                    continue
                if request_id and rec.get("request_id") != request_id:
                    continue
                if search and not _holds(rec, search.lower()):
                    continue
                rec["cursor"] = f"{seg}:{off}"
                if hits := _guard_hits(rec.get("guard")):
                    rec["guard_hits"] = hits
                out.append(rec)
            break
        except CoreError as exc:
            if exc.code != "Corrupt":
                break  # it would repeat at once and never end
            # mid-file corruption is reported once by the reader; keep reading after it
    if after is not None:
        out = out[:LOG_LIMIT]
    counts = {"matched": len(out), "failed": sum(map(_failed, out))}
    if after is None:
        out = out[-LOG_LIMIT:]
    if after is not None and len(out) == LOG_LIMIT:
        last = tuple(int(x) for x in out[-1]["cursor"].split(":"))  # type: ignore[assignment]
    return out, last, counts


def _failed(rec: dict[str, Any]) -> bool:
    status = rec.get("status")
    return isinstance(status, int) and status >= 400


SEARCHED = ("method", "route", "request_id", "model", "error_code", "input", "output")


def _holds(rec: dict[str, Any], text: str) -> bool:
    values = (rec.get(k) for k in SEARCHED)
    return any(text in (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)).lower() for v in values if v)


def _guard_hits(guard: Any) -> list[dict[str, Any]]:
    """The guard checks of one request that found something or could not run, one row per side and check: `side`,
    `check`, `action`, and what the record's `checks` entry holds (`CHECK_FIELDS`). A custom row adds `guards`, the
    numbers of the custom guards that acted.

    The older fields (`pii`, `blocklist`, `custom`) repeat what `checks` says, so they are read only for a check that
    has no entry: records written before `checks` existed. Schema results are only in the older fields. The record
    holds actions, rule ids and counts, never text."""
    rows: list[dict[str, Any]] = []
    if not isinstance(guard, dict):
        return rows
    for side in ("input", "output"):
        rep = guard.get(side)
        if not isinstance(rep, dict):
            continue
        action = rep.get("action") or "pass"
        custom = [(i, a) for i, a in enumerate(rep.get("custom") or [], 1) if a != "ok"]
        guards = {"guards": [i for i, _ in custom]} if custom else {}
        entries = [e for e in rep.get("checks") or [] if isinstance(e, dict) and e.get("check")]
        found: list[dict[str, Any]] = []
        for e in entries:
            row = {k: e[k] for k in CHECK_FIELDS if k in e}
            if e["check"] == "custom":
                row |= guards
                if row.get("action") == "pass" and custom:
                    row["action"] = "replace"  # the audit entry of a guard that replaced text says pass
            if row.get("action", "pass") != "pass":
                found.append(row)
        seen = {e["check"] for e in entries}
        if "pii" not in seen and (kinds := {k: n for k, n in (rep.get("pii") or {}).items() if n}):
            found.append({"check": "pii", "action": action, "counts": kinds})
        if "blocklist" not in seen and rep.get("blocklist"):
            found.append({"check": "blocklist", "action": action, "counts": {"hits": rep["blocklist"]}})
        if "custom" not in seen and custom:
            found.append({"check": "custom", "action": custom[-1][1], **guards})
        failed, retries = rep.get("schema") == "failed", rep.get("retries")
        if failed or retries:
            found.append({"check": "schema", "action": "block" if failed else "retry"}
                         | ({"counts": {"retries": retries}} if retries else {}))
        if not found and action != "pass":
            found.append({"check": "other", "action": action})  # an old record says no more, for example max_chars
        rows += [{"side": side, **f} for f in found]
    return rows


def _parse_cursor(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    try:
        seg, off = raw.split(":")
        return int(seg), int(off)
    except ValueError:
        raise HTTPError(422, "invalid_request", "after must look like <segment>:<offset>") from None
