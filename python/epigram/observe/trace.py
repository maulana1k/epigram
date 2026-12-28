"""Request traces.

One `Trace` per request, reached as ``ctx.trace``. The pipeline records its own spans (``epigram.request`` as the
root, then ``epigram.auth``, ``epigram.body``, ``epigram.policy``, ``epigram.limits``, ``epigram.budget``, ``epigram.handler``,
``epigram.model`` per attempt, ``epigram.stream``, ``epigram.account``); handlers add their own with
``ctx.trace.span(name, **attrs)``. The finished trace is stored inline in the request's ``EV_REQUEST`` record, so it is
written atomically with the record and covered by retention and purge.

Recording is a list append per span on the event loop thread: no locks, no awaits, no I/O. Text in span attributes
is redacted once, when the record is built (``Trace.record``), never while the request runs.

Custom span names match ``[a-z0-9_.-]{1,64}`` and may not start with ``epigram.`` (``ValueError``). Attribute values are
``str``, ``int``, ``float`` or ``bool`` (``TypeError`` otherwise). At most ``[observe] max_spans`` spans are stored per
request; extra spans are counted in ``dropped`` and their handles do nothing.

The trace id is 32 lowercase hex characters (W3C trace context). An incoming ``traceparent`` header is accepted for
correlation: its trace id becomes the request's trace id. epigram never sends ``traceparent`` to model providers.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from epigram.types import Usage

__all__ = ["SpanHandle", "Trace", "parse_traceparent"]

AttrValue = str | int | float | bool

_NAME = re.compile(r"[a-z0-9_.-]{1,64}")
_TRACEPARENT = re.compile(r"([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
_ZERO_TRACE = "0" * 32
_ZERO_SPAN = "0" * 16

# The innermost open custom span, so nested `ctx.trace.span` blocks (also across `asyncio.gather` tasks, which copy
# the context) get the right parent.
_CURRENT: ContextVar[tuple[Trace, int] | None] = ContextVar("epigram_trace_span", default=None)

# Span slots: [parent, name, start (perf_counter s), end (s or None), status, attrs (dict or None), custom]
_PARENT, _NAME_I, _START, _END, _STATUS, _ATTRS, _CUSTOM = range(7)
_perf = time.perf_counter


def parse_traceparent(value: str | None) -> str | None:
    """The trace id of a valid W3C ``traceparent`` header value, else None (the request then gets a new id).

    Version ``00`` must be exactly ``00-<32 hex>-<16 hex>-<2 hex>``; later versions may append fields; version ``ff``,
    an all-zero trace id and an all-zero parent id are invalid."""
    if not value:
        return None
    value = value.strip()
    m = _TRACEPARENT.match(value)
    if m is None:
        return None
    version, trace_id, parent_id, _ = m.groups()
    if version == "ff" or trace_id == _ZERO_TRACE or parent_id == _ZERO_SPAN:
        return None
    if version == "00" and len(value) != 55:
        return None
    if len(value) > 55 and value[55] != "-":
        return None
    return trace_id


def new_trace_id() -> str:
    while True:
        tid = secrets.token_hex(16)
        if tid != _ZERO_TRACE:
            return tid


def _check_attrs(attrs: dict[str, Any]) -> None:
    for k, v in attrs.items():
        if not isinstance(v, (str, int, float, bool)):
            raise TypeError(f"span attribute {k!r} must be str, int, float or bool, not {type(v).__name__}")


class SpanHandle:
    """What ``with ctx.trace.span(...) as span`` gives: add attributes or mark the span failed."""

    __slots__ = ("_i", "_trace")

    def __init__(self, trace: Trace, i: int):
        self._trace = trace
        self._i = i

    def set(self, **attrs: AttrValue) -> None:
        """Add or replace attributes (``str``, ``int``, ``float``, ``bool``)."""
        _check_attrs(attrs)
        if self._i >= 0:
            self._trace._set(self._i, attrs)

    def error(self, message: str) -> None:
        """Mark the span failed. The message is stored as the attribute ``error`` and follows ``log_prompts``."""
        if self._i >= 0:
            span = self._trace._spans[self._i]
            span[_STATUS] = "error"
            self._trace._set(self._i, {"error": str(message)})


class _Step:
    """Context manager for one span: status ``error`` if the block raises, else ``ok`` (unless already set)."""

    __slots__ = ("_i", "_token", "_trace", "attrs", "custom", "name", "parent")

    def __init__(self, trace: Trace, name: str, parent: int | None, attrs: dict[str, Any] | None, custom: bool):
        self._trace = trace
        self.name, self.parent, self.attrs, self.custom = name, parent, attrs, custom
        self._i = -1
        self._token: Any = None

    def __enter__(self) -> SpanHandle:
        tr = self._trace
        parent = tr._parent() if self.custom else self.parent
        self._i = i = tr._begin(self.name, parent, self.attrs, self.custom)
        if self.custom and i >= 0:
            self._token = _CURRENT.set((tr, i))
        return SpanHandle(tr, i)

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._token is not None:
            try:
                _CURRENT.reset(self._token)
            except ValueError:  # closed from another context (an abandoned async generator): nothing to restore
                pass
            self._token = None
        self._trace._end(self._i, "error" if exc_type is not None else None)


class _PipeStep:
    """A pipeline step span (``Trace._step``): one object per step, which is also its own handle (``_i``)."""

    __slots__ = ("_i", "_trace", "name", "parent")

    def __init__(self, trace: Trace, name: str, parent: int | None):
        self._trace, self.name, self.parent = trace, name, parent
        self._i = -1

    def __enter__(self) -> Self:
        self._i = self._trace._begin(self.name, self.parent)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        i = self._i
        if i >= 0:
            span = self._trace._spans[i]
            if span[_END] is None:
                span[_END] = _perf()
            if exc_type is not None:
                span[_STATUS] = "error"


class TraceRecord(dict[str, Any]):
    """The ``trace`` object of an event record. ``usage`` holds the usage and cost of model spans, by span index. It is
    an attribute and not a key, so only the OTLP exporter sees it: the event log stores the dict alone."""

    __slots__ = ("usage",)

    def __init__(self, data: dict[str, Any], usage: dict[int, tuple[Usage, float]]):
        super().__init__(data)
        self.usage = usage


class Trace:
    """The trace of one request (``ctx.trace``)."""

    __slots__ = ("_base", "_spans", "_t0", "_usage", "dropped", "max_spans", "trace_id")

    def __init__(self, trace_id: str | None = None, *, max_spans: int = 256, t0: float | None = None):
        self.trace_id: str = trace_id or new_trace_id()
        self.max_spans = max(1, int(max_spans))
        self.dropped = 0
        self._t0 = time.perf_counter() if t0 is None else t0
        self._spans: list[list[Any]] = []
        self._usage: dict[int, tuple[Usage, float]] = {}  # model span index: what the call was charged for
        self._base: int | None = None  # default parent of custom and model spans (handler or stream span)

    # -- public ---------------------------------------------------------------------------------------------------
    def span(self, name: str, **attrs: AttrValue) -> _Step:
        """A custom span around a block: ``with ctx.trace.span("kb.lookup", source="faq") as span: ...``."""
        if not isinstance(name, str) or _NAME.fullmatch(name) is None:
            raise ValueError(f"span name {name!r} must match [a-z0-9_.-]{{1,64}}")
        if name.startswith("epigram."):
            raise ValueError(f"span name {name!r} uses the reserved prefix 'epigram.'")
        _check_attrs(attrs)
        return _Step(self, name, None, attrs or None, True)

    # -- pipeline (internal) --------------------------------------------------------------------------------------
    def _begin(self, name: str, parent: int | None, attrs: dict[str, Any] | None = None, custom: bool = False) -> int:
        """Open a span; returns its index, or -1 when the span limit is reached (counted in ``dropped``)."""
        spans = self._spans
        n = len(spans)
        if n >= self.max_spans:
            self.dropped += 1
            return -1
        # Custom attrs are copied (a `span(...)` context manager may be entered again); the pipeline's own attrs are
        # fresh dicts the trace may keep.
        spans.append([parent, name, _perf(), None, "ok", (dict(attrs) if custom else attrs) if attrs else None, custom])
        return n

    def _end(self, i: int, status: str | None = None, attrs: dict[str, Any] | None = None) -> None:
        if i < 0:
            return
        span = self._spans[i]
        if span[_END] is None:
            span[_END] = _perf()
        if status is not None:
            span[_STATUS] = status
        if attrs:
            if span[_ATTRS] is None:
                span[_ATTRS] = attrs  # a fresh dict from the pipeline
            else:
                span[_ATTRS].update(attrs)

    def _set(self, i: int, attrs: dict[str, Any]) -> None:
        span = self._spans[i]
        if span[_ATTRS] is None:
            span[_ATTRS] = dict(attrs)
        else:
            span[_ATTRS].update(attrs)

    def _parent(self) -> int | None:
        """The parent for a new custom or model span: the innermost open custom span of this trace in the current
        context, else the pipeline's current step (handler or stream span)."""
        cur = _CURRENT.get()
        if cur is not None and cur[0] is self and cur[1] >= 0:
            return cur[1]
        return self._base

    def _step(self, name: str, parent: int | None = 0) -> _PipeStep:
        return _PipeStep(self, name, parent)

    def _skipped(self, name: str, reason: str, parent: int | None = 0) -> None:
        """A pipeline step turned off by an ``unsafe_*`` option: zero-length span, status ``skipped``."""
        i = self._begin(name, parent, {"reason": reason})
        if i >= 0:
            span = self._spans[i]
            span[_END] = span[_START]
            span[_STATUS] = "skipped"

    def record(self, text: Callable[[str], str | None] | None = None, root_status: str | None = None) -> dict[str, Any]:
        """The ``trace`` object of the event record. ``text`` maps each string attribute of a custom span (and every
        ``error`` message) to what is stored: identity for ``log_prompts = "full"``, PII redaction for ``"redacted"``,
        None (drop) for ``"off"``. Spans still open are closed now with status ``error``."""
        now = _perf()
        t0 = self._t0
        out: list[dict[str, Any]] = []
        append = out.append
        for i, (parent, name, start, end, status, attrs, custom) in enumerate(self._spans):
            if end is None:
                end = now
                status = "error" if i else (root_status or status)
            elif i == 0 and root_status is not None:
                status = root_status
            # attrs are owned by this trace; the record takes them (the trace is finished)
            if attrs and text is not None and (custom or "error" in attrs):
                kept: dict[str, Any] = {}
                for k, v in attrs.items():
                    if isinstance(v, str) and (custom or k == "error"):
                        v = text(v)
                        if v is None:
                            continue
                    kept[k] = v
                attrs = kept
            append({
                "i": i,
                "parent": parent,
                "name": name,
                "start_ms": round((start - t0) * 1000, 3),
                "dur_ms": round((end - start) * 1000, 3),
                "status": status,
                "attrs": attrs or {},
            })
        return TraceRecord({"trace_id": self.trace_id, "dropped": self.dropped, "spans": out}, self._usage)
