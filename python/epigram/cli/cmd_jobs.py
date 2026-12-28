"""`epigram jobs list|show|cancel`: background jobs from the project's SQLite file.

They read and write `metadata.db` directly, like `epigram keys` and `epigram costs`, so they work while a server runs
(SQLite WAL) and need no API key. Output never holds a job's payload or checkpoint (they may carry personal data);
`error` is shown as stored, which follows `[storage] log_prompts` (redacted by default).

`cancel` moves a `queued` or `running` job to `cancelled` (a finished job is left as it is). A running job stops at its
next `job.chunks` boundary: the runner re-reads the job's state before each chunk. The command only writes the
database: it does not send the job's webhook (`POST /jobs/{id}/cancel` does).
"""

from __future__ import annotations

import argparse
from typing import Any

from epigram.cli._common import EXIT_USAGE, CliError, emit, format_table, load, with_store
from epigram.diagnostics import visible
from epigram.storage import db_path

STATES = ("queued", "running", "succeeded", "failed", "cancelled")
LIST_LIMIT_DEFAULT = 50
_COLUMNS = ("j.id AS id, j.name AS name, j.state AS state, j.attempt AS attempt, j.done AS done, j.total AS total, "
            "j.webhook AS webhook, j.error AS error, j.created_at AS created_at, j.updated_at AS updated_at, "
            "j.finished_at AS finished_at, j.recoveries AS recoveries, COALESCE(t.name, j.tenant_id) AS tenant")


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("jobs", parents=[common], help="list, show and cancel background jobs")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{list,show,cancel}")
    ls = cmds.add_parser("list", parents=[common], help="recent jobs, newest first")
    ls.add_argument("--state", choices=STATES, help="only jobs in this state")
    ls.add_argument("--name", help="only this job name")
    ls.add_argument("--tenant", help="only this tenant (by name)")
    ls.add_argument("--limit", type=int, default=LIST_LIMIT_DEFAULT, metavar="N",
                    help=f"most jobs to list (default: {LIST_LIMIT_DEFAULT})")
    ls.set_defaults(func=run_list)
    sh = cmds.add_parser("show", parents=[common], help="one job's status (never its payload)")
    sh.add_argument("job_id")
    sh.set_defaults(func=run_show)
    ca = cmds.add_parser("cancel", parents=[common], help="cancel a queued or running job")
    ca.add_argument("job_id")
    ca.set_defaults(func=run_cancel)


def _exists(config: Any) -> bool:
    return db_path(config).exists()


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """The JSON shape of one job: the `GET /jobs/{id}` status plus tenant. No payload, no checkpoint."""
    return {
        "job_id": row["id"], "name": row["name"], "state": row["state"], "attempt": row["attempt"],
        "progress": {"done": row["done"], "total": row["total"]}, "error": row["error"], "webhook": row["webhook"],
        "tenant": row["tenant"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        "finished_at": row["finished_at"],
    }


def _progress(job: dict[str, Any]) -> str:
    p = job["progress"]
    return f"{p['done']}/{p['total']}" if p["total"] is not None else str(p["done"])


async def _fetch(store: Any, job_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    def op(conn: Any) -> tuple[Any, Any]:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM jobs j LEFT JOIN tenants t ON t.id = j.tenant_id WHERE j.id = ?", (job_id,)
        ).fetchone()
        if row is None:
            return None, None
        hook = conn.execute(
            "SELECT webhook, state, attempts, last_error, finished_at FROM webhook_deliveries WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return dict(row), (dict(hook) if hook is not None else None)

    return await store.run(op)


async def query_jobs(store: Any, *, state: str | None = None, name: str | None = None, tenant: str | None = None,
                     limit: int = LIST_LIMIT_DEFAULT, more: str = "") -> list[dict[str, Any]]:
    """Rows of recent jobs, newest first. `more`: further columns for a caller in this package."""
    where, params = [], []
    for column, value in (("j.state", state), ("j.name", name), ("t.name", tenant)):
        if value is not None:
            where.append(f"{column} = ?")
            params.append(value)
    sql = (f"SELECT {_COLUMNS}{more} FROM jobs j LEFT JOIN tenants t ON t.id = j.tenant_id"
           f"{' WHERE ' + ' AND '.join(where) if where else ''} "
           "ORDER BY j.created_at DESC, j.id LIMIT ?")
    return await store.run(lambda conn: [dict(r) for r in conn.execute(sql, (*params, limit)).fetchall()])


def list_jobs(config: Any, *, state: str | None = None, name: str | None = None, tenant: str | None = None,
              limit: int = LIST_LIMIT_DEFAULT) -> list[dict[str, Any]]:
    """Recent jobs, newest first, in the `GET /jobs/{id}` shape plus tenant. Never the payload or checkpoint."""

    async def go(store: Any) -> list[dict[str, Any]]:
        return await query_jobs(store, state=state, name=name, tenant=tenant, limit=limit)

    return [_public(r) for r in with_store(config, go)] if _exists(config) else []


def job_detail(job: dict[str, Any], hook: dict[str, Any] | None) -> dict[str, Any]:
    """`_public` plus `recoveries` and `webhook_delivery`, from the two rows of `_fetch`."""
    data = _public(job)
    data["recoveries"] = job["recoveries"]
    data["webhook_delivery"] = None if hook is None else {
        "state": hook["state"], "attempts": hook["attempts"], "last_error": hook["last_error"],
        "finished_at": hook["finished_at"],
    }
    return data


def show_job(config: Any, job_id: str) -> dict[str, Any] | None:
    """One job's status (as `list_jobs`) plus `recoveries` and `webhook_delivery`; None when there is no such job."""
    job, hook = with_store(config, lambda store: _fetch(store, job_id)) if _exists(config) else (None, None)
    return None if job is None else job_detail(job, hook)


def run_list(args: argparse.Namespace) -> int:
    config = load(args)
    if args.limit < 1:
        raise CliError("--limit must be at least 1", EXIT_USAGE)
    jobs = list_jobs(config, state=args.state, name=args.name, tenant=args.tenant, limit=args.limit)
    headers = ["JOB ID", "NAME", "STATE", "ATTEMPT", "PROGRESS", "TENANT", "CREATED"]
    rows = [(j["job_id"], j["name"], j["state"], j["attempt"], _progress(j), j["tenant"], j["created_at"]) for j in jobs]

    def human() -> None:
        print(format_table(headers, rows) if rows else "No jobs.")

    return emit(args, command="jobs list", ok=True, data={"jobs": jobs}, human=human)


def run_show(args: argparse.Namespace) -> int:
    config = load(args)
    data = show_job(config, args.job_id)
    if data is None:
        raise CliError(f"no job with id {args.job_id!r} (see `epigram jobs list`)")

    def human() -> None:
        for key in ("job_id", "name", "state", "tenant", "attempt"):
            print(f"{key + ':':<12}{visible(str(data[key]))}")
        print(f"{'progress:':<12}{_progress(data)}")
        for key in ("created_at", "updated_at", "finished_at", "webhook", "error"):
            if data[key] is not None:
                print(f"{key + ':':<12}{visible(str(data[key]))}")
        if data["webhook_delivery"] is not None:
            d = data["webhook_delivery"]
            print(f"{'delivery:':<12}{d['state']} after {d['attempts']} attempt(s)")

    return emit(args, command="jobs show", ok=True, data=data, human=human)


def run_cancel(args: argparse.Namespace) -> int:
    config = load(args)

    async def go(store: Any) -> tuple[dict[str, Any] | None, str | None]:
        from epigram.storage.jobs_sqlite import SqliteJobStore

        before, _ = await _fetch(store, args.job_id)
        if before is None:
            return None, None
        if before["state"] in ("queued", "running"):
            await SqliteJobStore(store).finish(args.job_id, "cancelled", None)
        after, _ = await _fetch(store, args.job_id)
        return after, before["state"]

    job, was = with_store(config, go) if _exists(config) else (None, None)
    if job is None:
        raise CliError(f"no job with id {args.job_id!r} (see `epigram jobs list`)")
    data = {**_public(job), "was": was, "cancelled": was in ("queued", "running") and job["state"] == "cancelled"}

    def human() -> None:
        if data["cancelled"]:
            note = " (a running job stops at its next chunk)" if was == "running" else ""
            print(f"Cancelled job {job['id']} ({visible(job['name'])}){note}")
        else:
            print(f"Job {job['id']} ({visible(job['name'])}) is already {job['state']}; nothing changed")

    return emit(args, command="jobs cancel", ok=True, data=data, human=human)
