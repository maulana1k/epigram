"""Background jobs.

A job file in ``app/jobs/`` defines one or more jobs::

    # app/jobs/embed_docs.py
    from pydantic import BaseModel

    from epigram import Job, job


    class EmbedDocs(BaseModel):
        rows: list[str]


    @job("embed-docs", concurrency=4, retries=3)
    async def embed_docs(job: Job, req: EmbedDocs) -> None:
        async for chunk in job.chunks(req.rows, size=50):
            await job.ctx.models["embedder"].embed(list(chunk))

The handler is ``async``; its first parameter is the `Job`, its second the typed payload (any type pydantic can
validate, usually a model). ``POST /jobs/{name}`` validates the body against that type and answers 202 with the job id;
the in-process runner (``epigram.jobs.runner``) runs it later under a lease.

Resume: ``job.chunks(items, size)`` saves a checkpoint after each chunk (the next item index, under
`CHUNK_OFFSET_KEY`), so a job that is killed or drained restarts at the first chunk that did not finish. A chunk may
therefore run twice: make the work inside one chunk safe to repeat. ``await job.save({...})`` stores a checkpoint of
your own; ``job.checkpoint`` returns the last one on the next attempt.

``job.ctx`` is a `Context` metered against the submitting API key and tenant: every ``ctx.models[name]`` call gets the
per-call policy pack (input caps, output cap, token bucket, budget check) and its cost lands on the submitting key.
A revoked submitting key, or ``POST /jobs/{id}/cancel``, stops the job at its next chunk.

epigram never logs or returns job payloads (they may hold personal data); a failed attempt's stored error follows
``[storage] log_prompts`` (redacted by default).

This module is imported by job files, so it stays light: no asyncio, pydantic, storage or server imports at import
time (decision A16).
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover
    from epigram.context import Context

__all__ = ["CHUNK_OFFSET_KEY", "JOB_ATTR", "Job", "JobRecord", "JobState", "JobStore", "job"]

# Contract with discovery (epigram.conventions.jobs): @job sets this attribute to {"name", "concurrency", "retries"}.
JOB_ATTR = "__epigram_job__"
# The checkpoint key job.chunks() keeps the next item index under.
CHUNK_OFFSET_KEY = "chunk_offset"

JobState = Literal["queued", "running", "succeeded", "failed", "cancelled"]
TERMINAL_STATES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")

F = TypeVar("F", bound=Callable[..., Any])
T = TypeVar("T")


def job(name: str, *, concurrency: int = 1, retries: int = 0) -> Callable[[F], F]:
    """Register an ``async def handler(job: Job, payload: <type>)`` in ``app/jobs/`` as job ``name``.

    ``name`` is used in ``POST /jobs/{name}`` (letters, digits, ``-`` and ``_``, at most 64 characters).
    ``concurrency``: most runs of this job at the same time (the runner's ``[jobs] workers`` caps all jobs together).
    ``retries``: how often a failed run is retried (with backoff) before the job is ``failed``."""
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise ValueError(f"@job name must be 1 to 64 letters, digits, '-' or '_' (starting with a letter or digit); got {name!r}")
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1:
        raise ValueError(f"@job({name!r}) concurrency must be an int >= 1; got {concurrency!r}")
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
        raise ValueError(f"@job({name!r}) retries must be an int >= 0; got {retries!r}")

    def deco(fn: F) -> F:
        setattr(fn, JOB_ATTR, {"name": name, "concurrency": concurrency, "retries": retries})
        return fn

    return deco


@dataclass(frozen=True)
class JobRecord:
    """One stored job. ``payload`` is the validated payload as JSON bytes; it is left out of ``repr`` so a logged
    record never carries it."""

    id: str
    tenant_id: str
    key_id: str
    name: str
    state: JobState
    attempt: int
    payload: bytes = field(repr=False)
    idempotency_key: str | None = None
    webhook: str | None = None
    checkpoint: dict[str, Any] | None = field(default=None, repr=False)
    done: int = 0
    total: int | None = None
    error: str | None = field(default=None, repr=False)
    created_at: str = ""
    updated_at: str = ""
    finished_at: str | None = None
    recoveries: int = 0  # times the job was found running after the server process died (crash cap, migration 0005)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES


@runtime_checkable
class JobStore(Protocol):
    """Storage seam for jobs (C2, C3). The SQLite implementation is ``epigram.storage.jobs_sqlite.SqliteJobStore``.

    ``finish`` moves a ``queued`` or ``running`` job to ``state`` and clears its lease; it never changes a finished job
    (the first transition wins). ``finish(id, "queued", None)`` hands a running job back to the queue without counting
    the attempt (drain); ``finish(id, "queued", error)`` schedules a retry after a backoff."""

    async def submit(
        self, tenant_id: str, key_id: str, name: str, payload: bytes, idempotency_key: str | None, webhook: str | None
    ) -> JobRecord: ...

    async def lease(self, worker: str, lease_s: float) -> JobRecord | None: ...

    async def checkpoint(self, job_id: str, checkpoint: dict[str, Any] | None, done: int, total: int | None) -> None: ...

    async def finish(self, job_id: str, state: JobState, error: str | None) -> None: ...

    async def get(self, tenant_id: str, job_id: str) -> JobRecord | None: ...

    async def purge_tenant(self, tenant_id: str) -> int: ...


class JobInterrupted(BaseException):
    """Raised inside a running job at a chunk boundary when it must stop: drained (``reason="drain"``), cancelled
    (``"cancelled"``) or its submitting key was revoked (``"key_revoked"``). A BaseException so that a handler's
    ``except Exception`` does not swallow it."""

    def __init__(self, reason: Literal["drain", "cancelled", "key_revoked"]):
        super().__init__(reason)
        self.reason = reason


class _Host(Protocol):  # the runner side of a Job (epigram.jobs.runner)
    async def gate(self, job: Job) -> None: ...

    async def persist(self, job: Job) -> None: ...

    def progressed(self, job: Job) -> None: ...


class Job:
    """What a job handler gets as its first parameter."""

    def __init__(
        self,
        *,
        id: str,
        name: str,
        attempt: int,
        ctx: Context,
        checkpoint: dict[str, Any] | None = None,
        done: int = 0,
        total: int | None = None,
        host: _Host | None = None,
    ):
        self.id = id
        self.name = name
        self.attempt = attempt
        self.ctx = ctx
        self._checkpoint = dict(checkpoint) if checkpoint is not None else None
        self._done = done
        self._total = total
        self._host = host

    @property
    def checkpoint(self) -> dict[str, Any] | None:
        """The last saved checkpoint (from an earlier attempt too), or None."""
        return dict(self._checkpoint) if self._checkpoint is not None else None

    @property
    def done(self) -> int:
        return self._done

    @property
    def total(self) -> int | None:
        return self._total

    def progress(self, done: int, total: int | None = None) -> None:
        """Record progress (absolute: items done so far, and the total when known). Stored with the next checkpoint,
        and soon after this call in the background."""
        if isinstance(done, bool) or not isinstance(done, int) or done < 0:
            raise ValueError(f"job.progress(done) must be an int >= 0; got {done!r}")
        if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
            raise ValueError(f"job.progress(total) must be an int >= 0 or None; got {total!r}")
        self._done = done
        if total is not None:
            self._total = total
        if self._host is not None:
            self._host.progressed(self)

    async def save(self, checkpoint: dict[str, Any]) -> None:
        """Store `checkpoint` (a JSON-serializable dict) with the current progress. The next attempt of this job
        reads it back from `job.checkpoint`."""
        if not isinstance(checkpoint, dict):
            raise TypeError(f"job.save() takes a dict; got {type(checkpoint).__name__}")
        self._checkpoint = dict(checkpoint)
        if self._host is not None:
            await self._host.persist(self)

    async def chunks(self, items: Sequence[T], size: int) -> AsyncIterator[Sequence[T]]:
        """Yield ``items`` in slices of ``size``, starting after the last finished chunk of an earlier attempt.

        A chunk counts as finished when the loop asks for the next one (or ends): then the checkpoint
        (``{CHUNK_OFFSET_KEY: <next index>}``, merged into your own) and the progress (items done of ``len(items)``)
        are stored. Before each chunk the job stops if it was cancelled, its key was revoked or the server drains.
        Pass the same ``items`` in the same order on every attempt."""
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise ValueError(f"job.chunks(size) must be an int >= 1; got {size!r}")
        total = len(items)
        start = 0
        if self._checkpoint is not None:
            raw = self._checkpoint.get(CHUNK_OFFSET_KEY, 0)
            start = raw if isinstance(raw, int) and not isinstance(raw, bool) else 0
            start = max(0, min(start, total))
        self._total = total
        self._done = max(self._done, start)
        for i in range(start, total, size):
            if self._host is not None:
                await self._host.gate(self)
            yield items[i : i + size]
            end = min(i + size, total)
            self._done = end
            await self.save({**(self._checkpoint or {}), CHUNK_OFFSET_KEY: end})
