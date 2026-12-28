"""EventSink over the C++ segment log, and tenant purge of the log.

`write` is synchronous and never raises: the record is serialized compactly and appended to the log buffer
(`EventLog.append`). A background task flushes every second while the loop runs; `flush()` and `close()` flush
on demand. Failures are counted in `failures` (exported as a metric).

`purge_tenant_events` runs offline only: the caller holds the data directory lock exclusively
(`epigram.storage.lock.acquire_exclusive`), so no writer appends while segments are rewritten.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from epigram import _core
from epigram.errors import CoreError

log = logging.getLogger("epigram.storage")
# Built once: json.dumps with non-default options builds a new encoder on every call (one record per request).
_encode = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False).encode

# Record types, mirroring `EvType` in core/include/epigram/evlog.hpp.
EV_REQUEST = 1
EV_KEY = 2
EV_SYSTEM = 3

FLUSH_INTERVAL_S = 1.0


class EvlogSink:
    def __init__(self, dir: Path, segment_bytes: int):
        self.dir = Path(dir)
        self.segment_bytes = int(segment_bytes)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._log: Any = _core.EventLog.open(str(self.dir), self.segment_bytes)
        self._flusher: asyncio.Task[None] | None = None
        self.failures = 0
        self.written = 0

    def write(self, record: dict[str, Any]) -> None:
        try:
            if self._log is None:
                raise RuntimeError("event sink is closed")
            self._log.append(EV_REQUEST, _encode(record))
            self.written += 1
        except Exception as exc:  # noqa: BLE001  (contract: write never raises)
            self.failures += 1
            log.warning("event record dropped: %s", type(exc).__name__)
            return
        self._ensure_flusher()

    def _ensure_flusher(self) -> None:
        if self._flusher is not None and not self._flusher.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop: flush() / close() flush explicitly
        self._flusher = loop.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        while self._log is not None:
            await asyncio.sleep(FLUSH_INTERVAL_S)
            await self.flush()

    async def flush(self) -> None:
        evlog = self._log
        if evlog is None:
            return
        try:
            await asyncio.to_thread(evlog.flush)  # flush releases the GIL; keep it off the event loop
        except Exception as exc:  # noqa: BLE001  (flush failures are counted, never raised)
            self.failures += 1
            log.warning("event log flush failed: %s", exc)

    async def prune(self, retention_days: int, now_ms: int | None = None) -> None:
        """Delete closed segments last modified more than `retention_days` ago (the active segment stays)."""
        evlog = self._log
        if evlog is None or retention_days <= 0:
            return
        now = int(time.time() * 1000) if now_ms is None else now_ms
        cutoff = now - retention_days * 86_400_000
        try:
            await asyncio.to_thread(evlog.delete_segments_before, cutoff)
        except Exception as exc:  # noqa: BLE001  (retention failures are logged, never raised)
            log.warning("event log retention failed: %s", exc)

    async def close(self) -> None:
        flusher, self._flusher = self._flusher, None
        if flusher is not None and not flusher.done():
            flusher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await flusher
        await self.flush()
        self._log = None  # the C++ destructor flushes again (best effort) and closes the segment


# ------------------------------------------------------------------ tenant purge

_SEGMENT_RE = re.compile(r"^\d{10}\.evlog$")
_LEFTOVER_RE = re.compile(r"^\d{10}\.evlog\.tmp$")


@dataclass
class SegmentPurge:
    segment: str  # file name, for example 0000000001.evlog
    records_removed: int


@dataclass
class EventPurgeResult:
    segments: list[SegmentPurge] = field(default_factory=list)  # rewritten (or, in a dry run, to be rewritten)
    corrupt: list[str] = field(default_factory=list)  # segments left unchanged because of corruption (F903)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (segment, reason): tenant data may remain (F901)

    @property
    def records_removed(self) -> int:
        return sum(s.records_removed for s in self.segments)


def _segment_files(dir: Path) -> list[tuple[int, Path]]:
    if not dir.is_dir():
        return []
    return sorted((int(p.name[:10]), p) for p in dir.iterdir() if _SEGMENT_RE.match(p.name))


def _tenant_offsets(path: Path, tenant_id: str) -> tuple[list[int], bool]:
    """Offsets of the tenant's records in one segment, and whether the segment has mid-file corruption."""
    recs, corrupt = _core.read_segment(str(path))
    offsets = []
    for _type, raw, _segment, offset in recs:
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("tenant_id") == tenant_id:
            offsets.append(offset)
    return offsets, bool(corrupt)


def purge_tenant_events(dir: Path, tenant_id: str, *, dry_run: bool = False) -> EventPurgeResult:
    """Rewrite every segment in `dir` without the records whose `tenant_id` equals `tenant_id`.

    Each segment is replaced atomically (`_core.rewrite_segment`), so a crash leaves every segment whole and a
    re-run finishes the job. Afterwards every segment is scanned for the tenant id's bytes; a hit is a failure.
    A torn tail (from a crashed server) that holds the tenant id is cut away, as server recovery would.
    """
    dir = Path(dir)
    result = EventPurgeResult()
    if not dir.is_dir():
        return result
    if not dry_run:
        for p in dir.iterdir():  # leftovers of an interrupted purge: other tenants' bytes only, safe to drop
            if _LEFTOVER_RE.match(p.name):
                p.unlink(missing_ok=True)
    needle = tenant_id.encode()
    for _seg, path in _segment_files(dir):
        try:
            offsets, corrupt = _tenant_offsets(path, tenant_id)
        except CoreError as exc:
            result.failed.append((path.name, f"cannot read: {exc}"))
            continue
        if corrupt:
            result.corrupt.append(path.name)
            if offsets or needle in path.read_bytes():
                result.failed.append((path.name, "corrupt segment holds the tenant's data and was left unchanged"))
            continue
        if not offsets and needle not in path.read_bytes():
            continue
        result.segments.append(SegmentPurge(path.name, len(offsets)))
        if dry_run:
            continue
        try:
            _core.rewrite_segment(str(path), offsets)
        except CoreError as exc:
            result.segments.pop()
            if exc.code == "Corrupt":
                result.corrupt.append(path.name)
            result.failed.append((path.name, str(exc)))
            continue
        if needle in path.read_bytes():
            result.failed.append((path.name, "the tenant id is still present after the rewrite"))
    return result
