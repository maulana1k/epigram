"""In-process job runner with SQLite leases and drain (seam C5).

One dispatcher task leases jobs from the `JobStore` while fewer than ``[jobs] workers`` runs are active (per-name
``@job(concurrency=...)`` is enforced by the store's lease query) and runs each in its own task. It wakes on submit
and when a run ends, and polls every `POLL_S` otherwise (retry backoff, expired leases).

A run: load the submitting key and tenant (a revoked key cancels the job), validate the stored payload, build
``job.ctx`` (a Context metered against that key: the per-call policy pack of ``ctx.models``, usage recorded on the key,
route ``/jobs/<name>``), call the handler. A heartbeat renews the lease every ``lease_s / 3`` seconds. Outcome:

- returns: ``succeeded``;
- raises: retried with backoff (``queued`` with the error) while ``attempt <= retries``, then ``failed``. The stored
  error is ``<ExceptionType>: <message>`` with the message following ``[storage] log_prompts`` (PII-redacted by
  default, dropped with ``off`` and when ``ctx.untrusted`` flagged something); logs carry the job id, name, attempt and exception type only, never the payload;
- stopped at a chunk boundary (`JobInterrupted`): drained jobs go back to the queue (the attempt does not count),
  revoked keys end ``cancelled``; ``POST /jobs/{id}/cancel`` marks the job ``cancelled`` and cancels its task.

Startup: ``running`` rows left by a killed process are handed back to the queue at once (`release_abandoned`; safe
because the server holds the data directory lock, decision A20), so a killed job resumes from its last checkpoint
(``job.chunks``) as soon as the server is back. Each such recovery is counted per job (``recoveries``): a job
found running after more than ``retries + 1`` process deaths is marked ``failed`` instead of run again, so a job that
crashes the process cannot loop forever (one crash still resumes). Drain (C5, at shutdown): stop leasing, let each run finish its current
chunk (``job.chunks`` checkpoints and then stops), release the leases; runs still going at the deadline are cancelled
and released, keeping their last checkpoint.

Webhook hook (``epigram/jobs/webhooks.py``): when ``[webhooks]`` is configured, the runner imports
``epigram.jobs.webhooks`` if it exists and calls ``create_listener(config, db)``, which returns a `FinishListener`
(or None). The runner calls ``await listener.start()`` at startup, ``await listener.job_finished(record)`` once for
every job that reaches ``succeeded``, ``failed`` or ``cancelled`` with ``record.webhook`` set (``record.webhook`` is a
``[webhooks.<name>]`` name, never a URL; ``record.payload`` must not be sent), and ``await listener.stop(timeout_s)``
during drain. ``job_finished`` should only enqueue (it runs on the worker's task); errors it raises are logged and
swallowed.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import os
import secrets
from typing import TYPE_CHECKING, Any, Protocol

from epigram.jobs import Job, JobInterrupted, JobRecord, JobStore

if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import Config
    from epigram.conventions.jobs import JobSpec
    from epigram.runtime.pipeline import Pipeline
    from epigram.storage.sqlite import SqliteStore

log = logging.getLogger("epigram.jobs")

POLL_S = 1.0
PRUNE_INTERVAL_S = 24 * 3600
MAX_ERROR_CHARS = 500


class FinishListener(Protocol):
    """Notified when jobs finish (implemented by ``epigram.jobs.webhooks``)."""

    async def start(self) -> None: ...

    async def job_finished(self, record: JobRecord) -> None: ...

    async def stop(self, timeout_s: float) -> None: ...


def load_listener(config: Config, db: SqliteStore) -> FinishListener | None:
    """``epigram.jobs.webhooks.create_listener(config, db)`` when webhooks are configured and the module exists."""
    if not config.webhooks:
        return None
    try:
        module = importlib.import_module("epigram.jobs.webhooks")
    except ModuleNotFoundError as exc:
        if exc.name == "epigram.jobs.webhooks":
            return None
        raise
    factory = getattr(module, "create_listener", None)
    return factory(config, db) if factory is not None else None


def crash_error(recoveries: int, retries: int) -> str:
    """Stored error for a job failed by the crash cap (no payload or exception text: there is none)."""
    return (
        f"the job was running when the server process died {recoveries} times (allowed: retries + 1 = {retries + 1}); "
        "it is not run again"
    )


def error_text(exc: BaseException, log_prompts: str) -> str:
    """What is stored for a failed attempt: the exception type, plus its message per ``log_prompts``."""
    name = type(exc).__name__
    if log_prompts == "off":
        return name
    msg = str(exc)
    if log_prompts != "full" and msg:
        from epigram import pii

        msg, _ = pii.redact(msg)
    text = f"{name}: {msg}" if msg else name
    return text[:MAX_ERROR_CHARS]


class _Run:
    """Runner-side state of one active run."""

    __slots__ = ("cancel_requested", "draining", "job", "persist_task", "record", "spec", "task", "tenant_id")

    def __init__(self, record: JobRecord, spec: JobSpec):
        self.record = record
        self.spec = spec
        self.tenant_id = record.tenant_id
        self.job: Job | None = None
        self.task: asyncio.Task[None] | None = None
        self.persist_task: asyncio.Task[None] | None = None
        self.draining = False
        self.cancel_requested = False


class JobRunner:
    def __init__(
        self,
        config: Config,
        specs: dict[str, JobSpec],
        store: JobStore,
        db: SqliteStore,
        pipeline: Pipeline,
        *,
        listener: FinishListener | None = None,
    ):
        self.config = config
        self.specs = specs
        self.store = store
        self.db = db
        self.pipeline = pipeline
        self.listener = listener
        self.worker = f"{os.getpid()}-{secrets.token_hex(4)}"
        self._active: dict[str, _Run] = {}
        self._wake = asyncio.Event()
        self._stopping = False
        self._loop_task: asyncio.Task[None] | None = None
        self._prune_task: asyncio.Task[None] | None = None
        self._notify_tasks: set[asyncio.Task[None]] = set()
        if hasattr(store, "concurrency"):
            store.concurrency = {n: s.concurrency for n, s in specs.items()}  # type: ignore[attr-defined]

    # -- lifecycle ---------------------------------------------------------------------------------------------------
    @property
    def active(self) -> int:
        return len(self._active)

    async def start(self) -> None:
        """Start leasing. No job files: nothing runs and nothing is read (the endpoints still answer)."""
        if not self.specs:
            return
        release = getattr(self.store, "release_abandoned", None)
        if release is not None:
            n = await release()
            if n:
                log.info("jobs: %d job(s) left running by an earlier process returned to the queue", n)
        if self.listener is not None:
            await self.listener.start()
        loop = asyncio.get_running_loop()
        self._loop_task = loop.create_task(self._dispatch(), name="epigram-jobs-dispatch")
        if hasattr(self.store, "prune_finished"):
            self._prune_task = loop.create_task(self._prune_loop(), name="epigram-jobs-prune")

    def wake(self) -> None:
        self._wake.set()

    async def drain(self, timeout_s: float) -> int:
        """Stop leasing; let active runs reach their next chunk boundary and release their leases. Runs still going
        after ``timeout_s`` are cancelled and released. Returns how many runs were cancelled."""
        self._stopping = True
        self._wake.set()
        for task in (self._loop_task, self._prune_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._loop_task = self._prune_task = None
        runs = list(self._active.values())
        for run in runs:
            run.draining = True
        tasks = [r.task for r in runs if r.task is not None]
        cancelled = 0
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=max(0.0, timeout_s))
            for task in pending:
                task.cancel()
                cancelled += 1
            if pending:
                await asyncio.wait(pending, timeout=5.0)
        if self._notify_tasks:
            await asyncio.wait(list(self._notify_tasks), timeout=5.0)
        if self.listener is not None:
            try:
                await self.listener.stop(timeout_s)
            except Exception:
                log.exception("job finish listener stop failed")
        return cancelled

    # -- API used by the endpoints -----------------------------------------------------------------------------------
    async def submit(
        self, tenant_id: str, key_id: str, name: str, payload: bytes, idempotency_key: str | None, webhook: str | None
    ) -> JobRecord:
        record = await self.store.submit(tenant_id, key_id, name, payload, idempotency_key, webhook)
        self._wake.set()
        if self.pipeline.recorder is not None:
            self.pipeline.recorder.started("job", record.id, name)
        return record

    async def cancel(self, tenant_id: str, job_id: str) -> JobRecord | None:
        """Cancel a queued or running job of ``tenant_id``. Finished jobs are returned unchanged; None when unknown."""
        record = await self.store.get(tenant_id, job_id)
        if record is None or record.terminal:
            return record
        await self.store.finish(job_id, "cancelled", None)
        run = self._active.get(job_id)
        if run is not None and run.tenant_id == tenant_id:
            run.cancel_requested = True
            if run.task is not None:
                run.task.cancel()  # its finally notifies the listener
        updated = await self.store.get(tenant_id, job_id)
        if run is None and updated is not None:
            await self._notify(updated)
        return updated

    # -- dispatch ----------------------------------------------------------------------------------------------------
    async def _dispatch(self) -> None:
        workers = self.config.jobs.workers
        lease_s = self.config.jobs.lease_s
        while not self._stopping:
            self._wake.clear()
            try:
                while len(self._active) < workers and not self._stopping:
                    record = await self.store.lease(self.worker, lease_s)
                    if record is None:
                        break
                    self._spawn(record)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("jobs: leasing failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), POLL_S)

    def _spawn(self, record: JobRecord) -> None:
        spec = self.specs.get(record.name)
        if spec is None:  # (the store leases only known names)
            return
        run = _Run(record, spec)
        self._active[record.id] = run
        run.task = asyncio.get_running_loop().create_task(self._run(run), name=f"epigram-job-{record.id}")

    async def _prune_loop(self) -> None:
        while True:
            try:
                n = await self.store.prune_finished(self.config.jobs.keep_finished_days)  # type: ignore[attr-defined]
                if n:
                    log.info("jobs: pruned %d finished job(s)", n)
            except Exception:
                log.exception("jobs: pruning finished jobs failed")
            await asyncio.sleep(PRUNE_INTERVAL_S)

    # -- one run -----------------------------------------------------------------------------------------------------
    def _context(self, record: JobRecord, key: Any, tenant: Any, scope: Any = None) -> Any:
        """A Context whose ``ctx.models`` calls are metered against the submitting key (decision A8 per-call pack)."""
        from epigram.context import Context
        from epigram.runtime.auth import Principal
        from epigram.runtime.pipeline import _Meter, _ModelsView, _Rec
        from epigram.runtime.policy import RoutePolicy
        from epigram.runtime.request_guards import RequestGuards

        p = self.pipeline
        rec = _Rec(request_id=record.id, route=f"/jobs/{record.name}", method="JOB", is_ai=False)
        rec.principal = Principal(key=key, tenant=tenant)
        rec.limit_id, rec.limit_profile, rec.persist_usage = key.id, key.limits_profile, True
        rec.tenant_id, rec.scope = tenant.id, scope
        meter = _Meter(p, rec, RoutePolicy())
        models = _ModelsView(p.registry, meter, None, tenant.id)
        guards = rec.guards = RequestGuards(p, rec, inline=True)  # for ctx.untrusted
        return Context(record.id, key, tenant, self.config, models, guards=guards)

    async def _principal(self, record: JobRecord) -> tuple[Any, Any] | None:
        """(key, tenant) when the submitting key is still live, else None."""
        found = await self.store.key_state(record.key_id)  # type: ignore[attr-defined]
        if found is None or found[0].revoked_at is not None:
            return None
        return found

    async def _run(self, run: _Run) -> None:
        record, spec = run.record, run.spec
        heartbeat: asyncio.Task[None] | None = None
        recorder = self.pipeline.recorder  # dev profile only
        scope = recorder.open(record.id, f"/jobs/{record.name}", job_id=record.id) if recorder is not None else None
        try:
            if record.recoveries > spec.retries + 1:  # it keeps killing the server process: stop retrying it
                log.warning("job %s (%s) failed: it was running when the server process died %d times", record.id,
                            record.name, record.recoveries)
                await self.store.finish(record.id, "failed", crash_error(record.recoveries, spec.retries))
                return
            principal = await self._principal(record)
            if principal is None:
                log.warning("job %s (%s) cancelled: the submitting API key is revoked", record.id, record.name)
                await self.store.finish(record.id, "cancelled", "the submitting API key was revoked")
                return
            from epigram.runtime.guards import read_late

            try:
                payload = read_late(spec.adapter.validate_json(record.payload), spec.adapter)
            except Exception:  # noqa: BLE001  (pydantic ValidationError or bad JSON: never logged, may hold PII)
                log.warning("job %s (%s): the stored payload no longer matches the job's payload type", record.id,
                            record.name)
                await self.store.finish(record.id, "failed", "the stored payload does not match the job's payload type")
                return
            job = run.job = Job(
                id=record.id, name=record.name, attempt=record.attempt, ctx=self._context(record, *principal, scope),
                checkpoint=record.checkpoint, done=record.done, total=record.total, host=_RunHost(self, run),
            )
            heartbeat = asyncio.get_running_loop().create_task(self._heartbeat(run))
            await spec.handler(job, payload)
            await self._persist(run)
            await self.store.finish(record.id, "succeeded", None)
        except JobInterrupted as stop:
            if stop.reason == "drain":
                await self._shielded(self.store.finish(record.id, "queued", None))
            elif stop.reason == "key_revoked":
                log.warning("job %s (%s) cancelled: the submitting API key was revoked", record.id, record.name)
                await self.store.finish(record.id, "cancelled", "the submitting API key was revoked")
            # "cancelled": the row is already cancelled
        except asyncio.CancelledError:
            if not run.cancel_requested:  # drain deadline or shutdown: keep the checkpoint, hand the job back
                await self._shielded(self.store.finish(record.id, "queued", None))
                raise
        except Exception as exc:  # noqa: BLE001  (a failed attempt)
            guards = run.job.ctx._guards if run.job is not None else None
            hide = guards is not None and guards.flagged and not self.config.guard.log_flagged_text
            text = error_text(exc, "off" if hide else self.config.storage.log_prompts)
            if scope is not None:
                scope.error(exc, f"job {record.name} (attempt {record.attempt})", always=True)
            retry = record.attempt <= spec.retries
            log.warning(
                "job %s (%s) attempt %d failed (%s)%s", record.id, record.name, record.attempt, type(exc).__name__,
                "; retrying" if retry else "",
            )
            with contextlib.suppress(Exception):
                await self._persist(run)
            await self.store.finish(record.id, "queued" if retry else "failed", text)
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
            if scope is not None:
                guards = run.job.ctx._guards if run.job is not None else None
                scope.close(guards is not None and guards.flagged and not self.config.guard.log_flagged_text)
            self._active.pop(record.id, None)
            self._wake.set()
            final = None
            with contextlib.suppress(Exception), anyio_shield():
                final = await self.store.get(record.tenant_id, record.id)
            if final is not None and final.terminal:
                self._spawn_notify(final)

    async def _shielded(self, aw: Any) -> None:
        with anyio_shield():
            try:
                await aw
            except Exception:
                log.exception("jobs: releasing a lease failed")

    async def _heartbeat(self, run: _Run) -> None:
        interval = max(0.05, self.config.jobs.lease_s / 3)
        while True:
            await asyncio.sleep(interval)
            try:
                await self._persist(run)
            except Exception:
                log.exception("jobs: lease renewal failed for %s", run.record.id)

    async def _persist(self, run: _Run) -> None:
        job = run.job
        if job is None:
            return
        await self.store.checkpoint(run.record.id, job._checkpoint, job._done, job._total)

    async def _gate(self, run: _Run) -> None:
        """Chunk boundary: stop when draining, cancelled or the submitting key was revoked."""
        if run.draining or self._stopping:
            raise JobInterrupted("drain")
        if run.cancel_requested:
            raise JobInterrupted("cancelled")
        current = await self.store.get(run.tenant_id, run.record.id)
        if current is None or current.state == "cancelled":
            raise JobInterrupted("cancelled")
        if await self._principal(run.record) is None:
            raise JobInterrupted("key_revoked")

    def _progressed(self, run: _Run) -> None:
        if run.persist_task is not None and not run.persist_task.done():
            return  # one write in flight: it stores the latest values when it runs

        async def write() -> None:
            await asyncio.sleep(0)
            try:
                await self._persist(run)
            except Exception:
                log.exception("jobs: progress write failed for %s", run.record.id)

        run.persist_task = asyncio.get_running_loop().create_task(write())

    def _spawn_notify(self, record: JobRecord) -> None:
        if self.listener is None or not record.webhook:
            return
        task = asyncio.get_running_loop().create_task(self._notify(record))
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)

    async def _notify(self, record: JobRecord) -> None:
        if self.listener is None or not record.webhook or not record.terminal:
            return
        try:
            await self.listener.job_finished(record)
        except Exception:
            log.exception("job finish listener failed for %s", record.id)


class _RunHost:
    """The `Job` side of the runner (``epigram.jobs._Host``)."""

    __slots__ = ("run", "runner")

    def __init__(self, runner: JobRunner, run: _Run):
        self.runner = runner
        self.run = run

    async def gate(self, job: Job) -> None:
        await self.runner._gate(self.run)

    async def persist(self, job: Job) -> None:
        await self.runner._persist(self.run)

    def progressed(self, job: Job) -> None:
        self.runner._progressed(self.run)


def anyio_shield() -> Any:
    import anyio

    return anyio.CancelScope(shield=True)
