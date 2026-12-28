"""`/webhooks`: the endpoints of `[webhooks.<name>]` and the deliveries, from the table `webhook_deliveries`.

What never leaves the server: the body of a delivery (only its size does), a signing secret (only whether its variable is
set), and an address beyond its host, because a path, a query and login data can each carry a secret. The stored error of a
delivery is not sent as it is either: `explain` turns the texts that `epigram.jobs.webhooks` writes into plain words, and
anything else into "an unknown error".

There is no way to send a failed delivery again: the dispatcher has none, and Studio does not write to its table.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.studio.api._common import Endpoint, require_store
from epigram.studio.api.config import visible

if TYPE_CHECKING:
    from epigram.app import Epigram

LIMIT = 100
STATES = ("delivered", "pending", "failed")
# Never `body` itself: only its length. The job can be gone, because finished jobs are pruned on their own.
_ROW = ("SELECT d.id, d.job_id, d.webhook, d.state, d.attempts, d.next_attempt, d.last_error, d.created_at, d.updated_at, "
        "d.finished_at, length(d.body) AS bytes, j.name AS job, j.state AS job_state "
        "FROM webhook_deliveries d LEFT JOIN jobs j ON j.id = d.job_id ")
_STATUS = re.compile(r"HTTP (\d{3})(?: \(redirects are not followed\))?")
_NETWORK = {  # what `httpx` calls it: in a few words, in a sentence, and what to do
    "ConnectError": ("No answer", "nothing answered at the address", "Check that the receiver runs, and its host and port"),
    "ConnectTimeout": ("Not reached in time", "the receiver could not be reached in time",
                       "Check that the receiver runs and can be reached from this machine"),
    "ReadTimeout": ("Too slow", "the receiver took too long to answer", "Let it answer at once and do its work afterwards"),
    "WriteTimeout": ("Too slow", "the receiver took too long to read it", "Look at the log of the receiver"),
    "ReadError": ("Connection broke", "the connection broke before an answer came", "Look at the log of the receiver"),
    "RemoteProtocolError": ("No valid answer", "the receiver closed the connection without a valid answer",
                            "Look at the log of the receiver"),
}
_ANSWERS = {
    400: "The receiver could not use the request. Look at its log",
    401: "The receiver must check the Epigram-Signature header, not a login. Compare its secret with yours",
    403: "Often a signature that does not match. Compare the secret of the receiver with yours",
    404: "Check the path of url in epigram.toml",
    405: "The address does not accept POST. Check url in epigram.toml",
    410: "The receiver says this address is gone. Change url in epigram.toml",
    429: "The receiver gets too many requests",
}


def routes(app: Epigram) -> list[Endpoint]:
    async def api_webhooks(request: Request) -> Response:
        """The endpoints, the number in each state, and the latest deliveries."""
        store, state = require_store(app), request.query_params.get("state") or None
        if state is not None and state not in STATES:
            raise HTTPError(422, "invalid_request", f"state must be one of {', '.join(STATES)}")

        def read(conn: Any) -> tuple[Any, ...]:
            where, args = ("WHERE d.state = ? ", (state, LIMIT)) if state else ("", (LIMIT,))
            return (
                conn.execute(_ROW + where + "ORDER BY d.created_at DESC, d.id LIMIT ?", args).fetchall(),
                conn.execute("SELECT state, attempts > 0 AS tried, COUNT(*) AS n FROM webhook_deliveries GROUP BY 1, 2").fetchall(),
                conn.execute("SELECT webhook, COUNT(*) AS n FROM jobs WHERE webhook IS NOT NULL GROUP BY 1").fetchall(),
            )

        rows, states, used = await store.run(read)
        counts = {s: sum(r["n"] for r in states if r["state"] == s) for s in STATES}
        retry = sum(r["n"] for r in states if r["state"] == "pending" and r["tried"])
        jobs = {r["webhook"]: r["n"] for r in used}
        return JSONResponse({
            "deliveries": [_row(app, r) for r in rows], "limit": LIMIT, "counts": {**counts, "retry": retry},
            "endpoints": [endpoint(name, w.url, w.secret_env, os.environ) | {"jobs": jobs.get(name, 0)}
                          for name, w in sorted(app.config.webhooks.items())],
            "keep_days": app.config.jobs.keep_finished_days, "sending": _sending(app), "has_jobs": bool(app.job_specs),
        }, headers={"Cache-Control": "no-store"})

    async def api_webhook(request: Request) -> Response:
        """One delivery."""
        wanted = request.path_params["delivery_id"]
        row = await require_store(app).run(lambda conn: conn.execute(_ROW + "WHERE d.id = ?", (wanted,)).fetchone())
        if row is None:
            raise HTTPError(404, "not_found", "no such delivery")
        return JSONResponse(_row(app, row) | {"sending": _sending(app)}, headers={"Cache-Control": "no-store"})

    return [Endpoint("GET", "/webhooks", api_webhooks), Endpoint("GET", "/webhooks/{delivery_id}", api_webhook)]


def _sending(app: Epigram) -> bool:
    """Whether the sender runs. It is a task of the job runner, which starts it only when the code defines a job."""
    task = getattr(app.jobs.listener, "_task", None) if app.jobs is not None else None
    return task is not None and not task.done()


def _row(app: Epigram, row: Any) -> dict[str, Any]:
    """`next_try`: when a delivery that failed before is sent again, in seconds since the epoch."""
    from epigram.jobs.webhooks import MAX_RETRIES

    retries = row["state"] == "pending" and row["attempts"] > 0
    return {
        **{k: row[k] for k in ("id", "job_id", "job", "job_state", "webhook", "state", "attempts", "created_at", "updated_at",
                               "finished_at", "bytes")},
        "tries": MAX_RETRIES + 1, "next_try": row["next_attempt"] if retries else None,
        "configured": row["webhook"] in app.config.webhooks, "error": explain(row["last_error"]),
    }


def endpoint(name: str, url: str, secret_env: str, env: Mapping[str, str]) -> dict[str, Any]:
    """What may be shown of one `[webhooks.<name>]` table. `host` is None when the address has none. `secret_env` is None
    when it does not look like the name of a variable: someone may have put the secret itself there."""
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        host, port = None, None
    if host and ":" in host:
        host = f"[{host}]"
    shown, _ = visible(("webhooks", name, "secret_env"), secret_env)
    return {"name": name, "host": f"{host}:{port}" if host and port else host, "secret_env": shown,
            "secret_set": bool(env.get(secret_env))}


def explain(error: str | None) -> dict[str, str] | None:
    """The stored error of a delivery in plain words, and what to do about it. Only known texts get through."""
    if not error:
        return None
    found = _STATUS.fullmatch(error)
    if error == "webhook not configured":
        said = ("Not in epigram.toml", "epigram.toml no longer has this webhook", "For new jobs, add its table again under the same name")
    elif error in _NETWORK:
        said = _NETWORK[error]
    elif found is None:
        said = ("Unknown error", "an unknown error stopped it", "The log of epigram dev names it")
    elif found[1].startswith("3"):
        said = (f"Answered {found[1]}", f"the receiver answered {found[1]}, a redirect",
                "epigram never follows one. Put the final address into epigram.toml")
    else:
        server = "The receiver has an error. Look at its log" if found[1].startswith("5") else "Look at the log of the receiver"
        said = (f"Answered {found[1]}", f"the receiver answered {found[1]}", _ANSWERS.get(int(found[1]), server))
    return dict(zip(("short", "text", "fix"), said, strict=True))
