"""Feedback capture.

A client posts a score for one answer to `POST /feedback/{request_id}` (the path `ctx.feedback_url` returns), with an
API key of scope `api`. One row per request id and tenant; a repeat post replaces it (last wins). The request is not
looked up when feedback is posted: the row is scoped to the posting key's tenant, and `epigram export feedback` joins it
only with that tenant's request records, so feedback can never attach to another tenant's request.

Feedback text is user-originated personal data. `correction` and `label` are stored per `[storage] log_prompts`, like
prompts in the event log: `"redacted"` (default) stores them PII-redacted with the `[pii] detectors`, `"full"` stores
them raw, `"off"` stores no correction (the label is still stored, redacted). A text the scanner cannot handle is
dropped, never stored raw. `epigram purge` deletes the tenant's rows (`storage/feedback_sqlite.py` registers the hook).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger("epigram.feedback")

SCORES = (-1, 0, 1)
MAX_LABEL_CHARS = 64
MAX_CORRECTION_BYTES = 8 * 1024


@dataclass(frozen=True, slots=True)
class FeedbackRecord:
    tenant_id: str
    request_id: str
    key_id: str
    score: int
    label: str | None
    correction: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class FeedbackStats:
    rows: int
    by_score: dict[int, int]
    mean_score: float | None
    with_correction: int


class FeedbackStore(Protocol):
    async def upsert(
        self, tenant_id: str, request_id: str, key_id: str, score: int, label: str | None, correction: str | None
    ) -> FeedbackRecord:
        """Insert the row, or replace score, label, correction and key of an existing one (keeps `created_at`)."""
        ...

    async def get(self, tenant_id: str, request_id: str) -> FeedbackRecord | None: ...

    async def list(self, since: str | None = None) -> list[FeedbackRecord]:
        """Every row, oldest `updated_at` first; `since` (ISO 8601) keeps rows updated at or after it."""
        ...

    async def stats(self, since: str | None = None) -> FeedbackStats:
        """Counts and scores only (never label or correction text)."""
        ...

    async def purge_tenant(self, tenant_id: str) -> int: ...


def redact_text(text: str | None, mode: str, kinds: Iterable[str] | None, *, drop_when_off: bool) -> str | None:
    """`text` as stored under `log_prompts = mode`. A scanner failure drops the text, never stores it raw."""
    if text is None or text == "":
        return text
    if mode == "full":
        return text
    if mode == "off" and drop_when_off:
        return None
    from epigram import pii

    try:
        out, _ = pii.redact(text, list(kinds) if kinds is not None else None)  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001  (never store unredacted text)
        log.warning("PII redaction of feedback text failed (%s); text not stored", type(exc).__name__)
        return None
    return out


def stored_texts(config: Any, label: str | None, correction: str | None) -> tuple[str | None, str | None]:
    """(label, correction) as the store keeps them under the project's `log_prompts` and `[pii] detectors`."""
    mode = config.storage.log_prompts
    kinds = config.pii.detectors
    return (
        redact_text(label, mode, kinds, drop_when_off=False),
        redact_text(correction, mode, kinds, drop_when_off=True),
    )


__all__ = [
    "MAX_CORRECTION_BYTES",
    "MAX_LABEL_CHARS",
    "SCORES",
    "FeedbackRecord",
    "FeedbackStats",
    "FeedbackStore",
    "redact_text",
    "stored_texts",
]
