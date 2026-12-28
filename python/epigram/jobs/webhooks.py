"""Job webhooks: signed, durable, retried notifications when a job finishes.

The job runner (``epigram.jobs.runner``) loads this module when ``[webhooks.<name>]`` tables are configured and calls
`create_listener` at startup. A client picks a webhook by **name** at submit (``POST /jobs/{name}?webhook=<name>``);
URLs come only from ``epigram.toml``, never from a request (SSRF).

Startup checks (``create_listener``, each a `StartupError` with diagnostic F114):

- the ``secret_env`` variable must be set and non-empty (the config loader only warns; startup refuses);
- ``url`` must be an absolute ``https://`` URL; ``http://`` is accepted only in the ``dev`` profile;
- ``url`` must not carry credentials (``user:password@``): they would sit in config and in error paths.

Delivery: when a job with a webhook reaches ``succeeded``, ``failed`` or ``cancelled``, `WebhookDispatcher.job_finished`
writes one row to ``webhook_deliveries`` (migration ``0005_webhooks.sql``; unique per job and webhook, so a repeated
notification is a no-op) and wakes the sender. The sender POSTs due rows; a ``2xx`` answer is delivered. Anything else
(another status, a timeout, a connection error) is retried up to `MAX_RETRIES` times with exponential backoff
(`BACKOFF_S`, doubling: 10, 20, 40, 80, 160 seconds), then the row is ``failed``. Redirects are never followed (a
``3xx`` counts as a failed attempt), so a receiver cannot bounce a delivery to another, possibly private, address.
Rows live in SQLite, so pending deliveries survive a restart; at startup the sender also enqueues jobs that finished
in the last `RECOVER_WINDOW_S` seconds without a delivery row (the process died between the two writes). Delivery
is at least once: a delivery in flight when the process dies is sent again, so receivers deduplicate on
``delivery_id``. Finished rows are pruned after ``[jobs] keep_finished_days``.

Body (JSON, UTF-8). It never carries the job's payload, checkpoint, output or error text::

    {"type": "job.finished", "delivery_id": "<32 hex>",
     "job": {"id": "<32 hex>", "name": "embed-docs", "state": "succeeded", "attempt": 1,
             "created_at": "<ISO 8601>", "finished_at": "<ISO 8601>"}}

Signature header: ``Epigram-Signature: t=<unix seconds>,v1=<hex>`` where ``v1`` is HMAC-SHA256, keyed with the
secret from ``secret_env`` (UTF-8), over ``t + "." + body`` (the exact request body bytes). ``t`` is the send time of
each attempt. A receiver verifies:

1. split the header on ``,`` into ``key=value`` pairs; take ``t`` and every ``v1``;
2. reject when ``abs(now - t)`` exceeds a tolerance (epigram's helper uses `TOLERANCE_S`, 300 seconds): replay guard;
3. compute ``hex(HMAC_SHA256(secret, f"{t}.".encode() + raw_body))`` and compare it with each ``v1`` in constant
   time (Python: ``hmac.compare_digest``); accept on a match;
4. parse the JSON only after the signature matches, and deduplicate on ``delivery_id``.

`verify` implements these steps. Logs name the webhook, job id, attempt and outcome (HTTP status or exception type);
they never hold the secret, the URL, the request body or the response body (``httpx``'s own request log lines for
webhook URLs are filtered out while the dispatcher runs).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from epigram.diagnostics import Diagnostic
from epigram.errors import StartupError
from epigram.jobs import TERMINAL_STATES, JobRecord

if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import Config, WebhookConfig
    from epigram.storage.sqlite import SqliteStore

log = logging.getLogger("epigram.jobs.webhooks")

SIGNATURE_HEADER = "Epigram-Signature"
EVENT_TYPE = "job.finished"
MAX_RETRIES = 5  # after the first attempt
BACKOFF_S = 10.0  # first retry delay; doubles per retry
TIMEOUT_S = 10.0  # per attempt
TOLERANCE_S = 300.0  # `verify`: largest accepted clock difference
POLL_S = 1.0  # longest sleep between looks at the queue
BATCH = 16  # due deliveries sent concurrently per pass
RECOVER_WINDOW_S = 24 * 3600.0
PRUNE_INTERVAL_S = 3600.0
USER_AGENT = "epigram-webhooks"


# -- signing -----------------------------------------------------------------------------------------------------------


def _key(secret: str | bytes) -> bytes:
    return secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)


def signature(secret: str | bytes, timestamp: int, body: bytes) -> str:
    """Hex HMAC-SHA256 of ``f"{timestamp}." + body`` keyed with ``secret``."""
    return hmac.new(_key(secret), f"{int(timestamp)}.".encode() + bytes(body), hashlib.sha256).hexdigest()


def sign(secret: str | bytes, timestamp: int, body: bytes) -> str:
    """The ``Epigram-Signature`` header value: ``t=<unix>,v1=<hex>``."""
    return f"t={int(timestamp)},v1={signature(secret, timestamp, body)}"


def verify(
    secret: str | bytes, header: str, body: bytes, *, tolerance_s: float = TOLERANCE_S, now: float | None = None
) -> bool:
    """Receiver-side check of a ``Epigram-Signature`` header (see the module docstring for the recipe). Malformed
    input (a header that is not text, a non-ASCII signature, a timestamp too large for a float) is False, never an
    exception."""
    if not isinstance(header, str) or not isinstance(body, bytes | bytearray | memoryview):
        return False
    try:
        return _verify(secret, header, body, tolerance_s, now)
    except (TypeError, ValueError, OverflowError):
        return False


def _verify(secret: str | bytes, header: str, body: bytes, tolerance_s: float, now: float | None) -> bool:
    timestamp: int | None = None
    candidates: list[bytes] = []
    for part in (header or "").split(","):
        k, sep, v = part.strip().partition("=")
        if not sep:
            continue
        if k == "t":
            try:
                timestamp = int(v)
            except ValueError:
                return False
        elif k == "v1":
            try:
                candidates.append(v.encode("ascii"))
            except UnicodeEncodeError:
                continue  # a hex signature is ASCII; anything else cannot match
    if timestamp is None or not candidates:
        return False
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance_s:
        return False
    expected = signature(secret, timestamp, body).encode("ascii")
    return any(hmac.compare_digest(expected, c) for c in candidates)


def delivery_body(delivery_id: str, record: JobRecord) -> bytes:
    """The JSON body for a finished job: ids, name, state, attempt and timestamps only."""
    doc = {
        "type": EVENT_TYPE,
        "delivery_id": delivery_id,
        "job": {
            "id": record.id,
            "name": record.name,
            "state": record.state,
            "attempt": record.attempt,
            "created_at": record.created_at,
            "finished_at": record.finished_at,
        },
    }
    return json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")


# -- startup checks ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Endpoint:
    name: str
    url: str = field(repr=False)
    secret: bytes = field(repr=False)


def _refuse(message: str, hint: str) -> StartupError:
    diag = Diagnostic.of("F114", message, file="epigram.toml", hint=hint, severity="error")
    return StartupError(f"F114: {message}", diagnostic=diag)


def check_endpoint(name: str, cfg: WebhookConfig, profile: str, env: Any) -> Endpoint:
    """Validate one ``[webhooks.<name>]`` table for startup; raises `StartupError` (F114)."""
    secret = env.get(cfg.secret_env) or ""
    if not secret:
        raise _refuse(
            f"webhooks.{name}.secret_env: environment variable {cfg.secret_env} is not set",
            "set it before starting the server; deliveries cannot be signed without it",
        )
    try:
        parts = urlsplit(cfg.url)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        parts, host = None, None
    if parts is None or parts.scheme not in ("https", "http") or not host:
        raise _refuse(f"webhooks.{name}.url: expected an absolute https:// URL", 'for example "https://<host>/epigram-jobs"')
    if parts.username is not None or parts.password is not None:
        raise _refuse(
            f"webhooks.{name}.url: credentials in the URL are not allowed",
            "receivers authenticate deliveries with the Epigram-Signature header",
        )
    if parts.scheme == "http" and profile != "dev":
        raise _refuse(
            f"webhooks.{name}.url: plain http is allowed only in the dev profile (profile {profile!r})",
            "use an https:// URL",
        )
    return Endpoint(name=name, url=cfg.url, secret=_key(secret))


def create_listener(config: Config, db: SqliteStore) -> WebhookDispatcher | None:
    """Runner hook: a dispatcher for the configured webhooks, or None when there are none. Raises `StartupError`
    (F114) for a missing secret or a URL that fails the checks above."""
    if not config.webhooks:
        return None
    endpoints = {n: check_endpoint(n, w, config.profile, os.environ) for n, w in sorted(config.webhooks.items())}
    return WebhookDispatcher(endpoints, db, keep_finished_days=config.jobs.keep_finished_days)


# -- dispatcher --------------------------------------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _tx(conn: sqlite3.Connection, fn: Any) -> Any:
    conn.execute("BEGIN IMMEDIATE")
    try:
        out = fn()
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return out


class _HideUrls(logging.Filter):
    """Drops ``httpx`` request log lines that name a webhook URL (it may carry a token in its path or query)."""

    def __init__(self, urls: list[str]):
        super().__init__()
        self.urls = sorted({u for url in urls for u in (url, str(httpx.URL(url)))}, key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        return not any(u in text for u in self.urls)


@dataclass(frozen=True)
class _Due:
    id: str
    job_id: str
    webhook: str
    body: bytes = field(repr=False)
    attempts: int


class WebhookDispatcher:
    """`epigram.jobs.runner.FinishListener` that stores and sends webhook deliveries.

    ``max_retries``, ``backoff_s`` and ``timeout_s`` default to the module constants; ``transport`` is an optional
    ``httpx`` transport (tests)."""

    def __init__(
        self,
        endpoints: dict[str, Endpoint],
        db: SqliteStore,
        *,
        keep_finished_days: int = 7,
        max_retries: int = MAX_RETRIES,
        backoff_s: float = BACKOFF_S,
        timeout_s: float = TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.endpoints = endpoints
        self.db = db
        self.keep_finished_days = keep_finished_days
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self.timeout_s = timeout_s
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._stopping = False
        self._last_prune = 0.0
        self._log_filter = _HideUrls([e.url for e in endpoints.values()])

    # -- FinishListener ------------------------------------------------------------------------------------------------
    async def start(self) -> None:
        logging.getLogger("httpx").addFilter(self._log_filter)  # httpx logs every request URL at INFO
        self._client = httpx.AsyncClient(
            follow_redirects=False,  # a 3xx is a failed attempt: never bounced to another address
            timeout=self.timeout_s,
            trust_env=False,  # no proxy or .netrc credentials picked up from the environment
            transport=self._transport,
            headers={"User-Agent": USER_AGENT},
        )
        try:
            n = await self.db.run(self._recover_missed)
            if n:
                log.info("webhooks: enqueued %d delivery(ies) for jobs that finished without one", n)
        except Exception:
            log.exception("webhooks: recovering missed deliveries failed")
        self._task = asyncio.get_running_loop().create_task(self._loop(), name="epigram-webhooks")

    async def job_finished(self, record: JobRecord) -> None:
        """Enqueue a delivery (durable) and wake the sender. Never sends inline."""
        if not record.webhook or record.state not in TERMINAL_STATES:
            return
        if record.webhook not in self.endpoints:
            log.warning("webhooks: job %s names webhook %r, which is not configured; not sent", record.id, record.webhook)
            return
        await self.db.run(lambda conn: self._insert(conn, record))
        self._wake.set()

    async def stop(self, timeout_s: float) -> None:
        """Stop sending: wait up to ``timeout_s`` for the current pass, then cancel it. Undelivered rows stay pending
        and are sent after the next start."""
        self._stopping = True
        self._wake.set()
        task, self._task = self._task, None
        if task is not None:
            _, pending = await asyncio.wait([task], timeout=max(0.0, timeout_s))
            if pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
        logging.getLogger("httpx").removeFilter(self._log_filter)

    # -- storage -------------------------------------------------------------------------------------------------------
    def _insert(self, conn: sqlite3.Connection, record: JobRecord) -> bool:
        delivery_id = uuid.uuid4().hex
        body = delivery_body(delivery_id, record)
        now = _now_iso()
        cur = _tx(
            conn,
            lambda: conn.execute(
                "INSERT INTO webhook_deliveries (id, job_id, tenant_id, webhook, body, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?) ON CONFLICT (job_id, webhook) DO NOTHING",
                (delivery_id, record.id, record.tenant_id, record.webhook, body, now, now),
            ),
        )
        return cur.rowcount == 1

    def _recover_missed(self, conn: sqlite3.Connection) -> int:
        from epigram.storage.jobs_sqlite import _record

        cutoff = datetime.fromtimestamp(time.time() - RECOVER_WINDOW_S, UTC).isoformat()
        marks = ",".join("?" for _ in TERMINAL_STATES)
        names = list(self.endpoints)
        rows = conn.execute(
            f"SELECT * FROM jobs j WHERE j.webhook IN ({','.join('?' for _ in names)}) AND j.state IN ({marks}) "
            "AND j.finished_at >= ? AND NOT EXISTS (SELECT 1 FROM webhook_deliveries d WHERE d.job_id = j.id "
            "AND d.webhook = j.webhook)",
            (*names, *TERMINAL_STATES, cutoff),
        ).fetchall()
        return sum(1 for row in rows if self._insert(conn, _record(row)))

    def _due(self, conn: sqlite3.Connection) -> tuple[list[_Due], float | None]:
        now = time.time()
        rows = conn.execute(
            "SELECT id, job_id, webhook, body, attempts FROM webhook_deliveries WHERE state = 'pending' "
            "AND next_attempt <= ? ORDER BY next_attempt, created_at LIMIT ?",
            (now, BATCH),
        ).fetchall()
        nxt = conn.execute("SELECT MIN(next_attempt) FROM webhook_deliveries WHERE state = 'pending'").fetchone()[0]
        due = [_Due(r["id"], r["job_id"], r["webhook"], bytes(r["body"]), int(r["attempts"])) for r in rows]
        return due, None if nxt is None else float(nxt)

    def _record_outcome(self, conn: sqlite3.Connection, item: _Due, ok: bool, error: str | None) -> str:
        now_iso = _now_iso()
        attempts = item.attempts + 1
        if ok:
            state, nxt, finished = "delivered", 0.0, now_iso
        elif attempts > self.max_retries:
            state, nxt, finished = "failed", 0.0, now_iso
        else:
            state, finished = "pending", None
            nxt = time.time() + self.backoff_s * (2 ** (attempts - 1))
        _tx(
            conn,
            lambda: conn.execute(
                "UPDATE webhook_deliveries SET state = ?, attempts = ?, next_attempt = ?, last_error = ?, "
                "updated_at = ?, finished_at = ? WHERE id = ? AND state = 'pending'",
                (state, attempts, nxt, error, now_iso, finished, item.id),
            ),
        )
        return state

    def _prune(self, conn: sqlite3.Connection) -> int:
        cutoff = datetime.fromtimestamp(time.time() - self.keep_finished_days * 86400, UTC).isoformat()
        return int(
            _tx(
                conn,
                lambda: conn.execute(
                    "DELETE FROM webhook_deliveries WHERE finished_at IS NOT NULL AND finished_at <= ?", (cutoff,)
                ),
            ).rowcount
        )

    # -- sending -------------------------------------------------------------------------------------------------------
    async def _loop(self) -> None:
        while not self._stopping:
            self._wake.clear()
            wait = POLL_S
            try:
                due, nxt = await self.db.run(self._due)
                if due:
                    await asyncio.gather(*(self._deliver(item) for item in due))
                    wait = 0.0  # look again at once: more may be due
                elif nxt is not None:
                    wait = min(POLL_S, max(0.0, nxt - time.time()))
                if time.time() - self._last_prune >= PRUNE_INTERVAL_S:
                    self._last_prune = time.time()
                    n = await self.db.run(self._prune)
                    if n:
                        log.info("webhooks: pruned %d finished delivery(ies)", n)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("webhooks: delivery pass failed")
            if self._stopping:
                break
            if wait > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), wait)

    async def _deliver(self, item: _Due) -> None:
        endpoint = self.endpoints.get(item.webhook)
        if endpoint is None:  # removed from epigram.toml since it was enqueued
            await self.db.run(lambda c: self._finish_unconfigured(c, item))
            log.warning("webhooks: delivery for job %s dropped: webhook %r is no longer configured", item.job_id,
                        item.webhook)
            return
        ok, error = await self._send(endpoint, item.body)
        state = await self.db.run(lambda c: self._record_outcome(c, item, ok, error))
        attempt = item.attempts + 1
        if ok:
            log.info("webhook %s: job %s delivered (attempt %d)", item.webhook, item.job_id, attempt)
        elif state == "failed":
            log.warning("webhook %s: job %s delivery failed after %d attempts (%s); giving up", item.webhook,
                        item.job_id, attempt, error)
        else:
            log.warning("webhook %s: job %s delivery attempt %d failed (%s); retrying", item.webhook, item.job_id,
                        attempt, error)

    def _finish_unconfigured(self, conn: sqlite3.Connection, item: _Due) -> None:
        now = _now_iso()
        _tx(
            conn,
            lambda: conn.execute(
                "UPDATE webhook_deliveries SET state = 'failed', last_error = ?, updated_at = ?, finished_at = ? "
                "WHERE id = ? AND state = 'pending'",
                ("webhook not configured", now, now, item.id),
            ),
        )

    async def _send(self, endpoint: Endpoint, body: bytes) -> tuple[bool, str | None]:
        """One POST. Returns (delivered, error); the error names the status or exception type only."""
        client = self._client
        if client is None:
            return False, "not started"
        headers = {"Content-Type": "application/json", SIGNATURE_HEADER: sign(endpoint.secret, int(time.time()), body)}
        try:
            async with client.stream("POST", endpoint.url, content=body, headers=headers) as resp:
                status = resp.status_code  # the response body is never read
        except httpx.HTTPError as exc:
            return False, type(exc).__name__
        if 200 <= status < 300:
            return True, None
        if 300 <= status < 400:
            return False, f"HTTP {status} (redirects are not followed)"
        return False, f"HTTP {status}"
