"""`/jobs`: background jobs, the jobs the app defines, and whether a worker runs them.

The rows are those of `epigram jobs`. The payload of a job can hold personal data, so it never leaves the server: only its
size and the names of its fields do. A new job by hand goes through the app's own `POST /jobs/{name}` with the dev key.
"""

from __future__ import annotations

import inspect
import json
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.cli.cmd_jobs import STATES, _fetch, _public, job_detail, query_jobs
from epigram.errors import HTTPError
from epigram.studio.api._common import Endpoint, require_store
from epigram.studio.api._recorder import read, relative

if TYPE_CHECKING:
    from epigram.app import Epigram

LIMIT = 100


def routes(app: Epigram) -> list[Endpoint]:
    async def api_jobs(request: Request) -> Response:
        """Recent jobs, newest first, the number in each state, the jobs in the code, and the worker."""
        store = require_store(app)
        state, name = request.query_params.get("state") or None, request.query_params.get("name") or None
        if state is not None and state not in STATES:
            raise HTTPError(422, "invalid_request", f"state must be one of {', '.join(STATES)}")
        rows = await query_jobs(store, state=state, name=name, limit=LIMIT, more=", j.run_after AS run_after")
        counts = await store.run(lambda conn: conn.execute("SELECT state, name, COUNT(*) FROM jobs GROUP BY state, name").fetchall())
        errors = await read(app, "job_errors", {})
        # Counted over the whole table: an old job without code can be behind the rows that are listed.
        lost = sorted({n for s, n, _ in counts if n not in app.job_specs and s in ("queued", "running")})
        return JSONResponse({
            "jobs": [_row(app, r, errors.get(r["id"])) for r in rows], "limit": LIMIT, "lost": lost,
            "counts": {s: sum(n for state, _, n in counts if state == s) for s in STATES},
            "defined": [_defined(app, spec) for spec in app.job_specs.values()], "worker": _worker(app),
        })

    async def api_job(request: Request) -> Response:
        return JSONResponse(await detail(request.path_params["job_id"]))

    async def detail(job_id: str) -> dict[str, Any]:
        store = require_store(app)
        job, hook = await _fetch(store, job_id)
        if job is None:
            raise HTTPError(404, "not_found", f"no job {job_id!r}")
        row = await store.run(lambda conn: conn.execute(
            "SELECT run_after, payload, key_id, (SELECT id FROM webhook_deliveries WHERE job_id = jobs.id) AS delivery "
            "FROM jobs WHERE id = ?", (job_id,)).fetchone())
        found = await app.job_store.key_state(row["key_id"])
        return {
            **job_detail(job, hook), **_row(app, {**job, "run_after": row["run_after"]}, (await read(app, "job_errors", {})).get(job_id)),
            "payload": _payload(app, job["name"], bytes(row["payload"])),
            "delivery_id": row["delivery"], "key_revoked": found is None or found[0].revoked_at is not None, "worker": _worker(app),
        }

    async def api_cancel(request: Request) -> Response:
        """As `POST /jobs/{id}/cancel` of the app: the webhook is called too. A job that has ended stays as it is."""
        record = await _record(request.path_params["job_id"])
        await _runner().cancel(record.tenant_id, record.id)
        return JSONResponse(await detail(record.id))

    async def api_again(request: Request) -> Response:
        """A new job with the payload, key and webhook of one that has ended."""
        old, runner = await _record(request.path_params["job_id"]), _runner()
        spec = app.job_specs.get(old.name)
        if spec is None:
            raise HTTPError(404, "not_found", f"no job named {old.name!r} in the code")
        if not old.terminal:
            raise HTTPError(422, "invalid_request", "this job has not ended yet")
        key = await app.job_store.key_state(old.key_id)
        if key is None or key[0].revoked_at is not None:
            raise HTTPError(422, "invalid_request", "the API key that submitted this job is revoked")
        try:
            spec.adapter.validate_json(old.payload)
        except ValueError:  # its message can quote the payload
            raise HTTPError(422, "invalid_request", "the stored payload no longer matches the payload type of the job") from None
        webhook = old.webhook if old.webhook in app.config.webhooks else None
        new = await runner.submit(old.tenant_id, old.key_id, old.name, old.payload, None, webhook)
        return JSONResponse({"job_id": new.id, "state": new.state}, status_code=202)

    def _runner() -> Any:
        if app.jobs is None:
            raise HTTPError(503, "upstream_unavailable", "the server is starting or shutting down")
        return app.jobs

    async def _record(job_id: str) -> Any:
        row = await require_store(app).run(lambda conn: conn.execute(
            "SELECT tenant_id FROM jobs WHERE id = ?", (job_id,)).fetchone())
        record = await app.job_store.get(row["tenant_id"], job_id) if row is not None else None
        if record is None:
            raise HTTPError(404, "not_found", f"no job {job_id!r}")
        return record

    return [
        Endpoint("GET", "/jobs", api_jobs),
        Endpoint("GET", "/jobs/{job_id}", api_job),
        Endpoint("POST", "/jobs/{job_id}/cancel", api_cancel),
        Endpoint("POST", "/jobs/{job_id}/again", api_again),
    ]


def _worker(app: Epigram) -> dict[str, Any]:
    """The worker is a task inside the server. It only starts when `app/jobs/` defines a job."""
    runner = app.jobs
    loop = runner._loop_task if runner is not None else None
    return {"running": loop is not None and not loop.done(), "active": runner.active if runner is not None else 0,
            "workers": app.config.jobs.workers}


def _row(app: Epigram, row: dict[str, Any], error: dict[str, Any] | None) -> dict[str, Any]:
    """`next_try`: when a queued job may run, in seconds since the epoch; None when at once. `at`: where its last error
    was raised, from the dev recorder."""
    spec = app.job_specs.get(row["name"])
    waits = row["state"] == "queued" and row["run_after"]
    at = {"file": error["file"], "line": error["line"], "fingerprint": error.get("fingerprint")} if error and row["error"] else None
    return {**_public(row), "next_try": row["run_after"] if waits else None, "at": at, "defined": spec is not None,
            "retries": spec.retries if spec is not None else None}


def _defined(app: Epigram, spec: Any) -> dict[str, Any]:
    try:
        line = inspect.getsourcelines(spec.handler)[1]
    except (OSError, TypeError):
        line = None
    return {"name": spec.name, "file": relative(app, spec.file), "line": line, "concurrency": spec.concurrency,
            "retries": spec.retries, "schema": spec.adapter.json_schema()}


def _payload(app: Epigram, name: str, raw: bytes) -> dict[str, Any]:
    """Size and field names. Names come from the payload type in the code: a key of a free-form dict can be data."""
    out: dict[str, Any] = {"bytes": len(raw), "fields": [], "other_fields": 0, "items": None}
    try:
        value = json.loads(raw)
    except ValueError:
        return out
    if isinstance(value, list):
        out["items"] = len(value)
    elif isinstance(value, dict):
        spec = app.job_specs.get(name)
        schema = spec.adapter.json_schema() if spec is not None else {}
        if "$ref" in schema:
            schema = schema.get("$defs", {}).get(schema["$ref"].rsplit("/", 1)[-1], {})
        known = schema.get("properties", {})
        out["fields"] = [k for k in value if k in known]
        out["other_fields"] = len(value) - len(out["fields"])
    return out
