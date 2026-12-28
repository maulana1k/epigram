"""Opt-in OTLP trace export (cloud seam C6).

Protocol: OTLP/HTTP with JSON encoding, `POST <endpoint>/v1/traces`, over `httpx` (no new dependency).
Specification: https://opentelemetry.io/docs/specs/otlp/

Checked against that page (v1.12.0 when fetched): path `/v1/traces`; `Content-Type: application/json`; trace and
span ids are hex strings, not base64; 64-bit integers (`*TimeUnixNano`) are decimal strings; enums are integers;
keys are lowerCamelCase; retryable HTTP statuses are 408, 429, 502, 503, 504 and nothing else; `Retry-After` on
429/503 is honoured (seconds or HTTP-date); HTTP 200 with `partialSuccess` is not retried.
UNVERIFIED against the fetched page (it does not list them; taken from the opentelemetry-proto definitions):
the body field names `resourceSpans`, `scopeSpans`, `spans`, `traceId`, `spanId`, `parentSpanId`, `startTimeUnixNano`,
`endTimeUnixNano`, `status.code`, `kind`, the AnyValue keys `stringValue`, `intValue`, `doubleValue`, `boolValue`,
and the integer values of SpanKind (1 internal, 2 server, 3 client) and StatusCode (0 unset, 1 ok, 2 error).
The spec says failure bodies are protobuf `Status` messages; this exporter never parses response bodies.

Design: `submit()` is synchronous, O(1) and never raises, so a request can never wait on export. Records go into
a bounded queue (2,048 traces); when it is full the new trace is dropped and counted. A background task converts and
sends batches; a failed batch is retried only for retryable statuses and network errors, then dropped and counted.
`stop()` flushes within a deadline. Disabled (empty endpoint) means `create_exporter` returns None: no task, no client,
no network.

Text: without `include_text`, string attributes are exported only for pipeline spans (names starting `epigram.`) and
only for a fixed set of non-text keys; error messages and request text are not exported. Which attributes
count as text is this module's own choice: the allow-list below.

Usage: an `epigram.model` span carries the tokens and cost its call was charged for (`TraceRecord.usage`), under the
OpenTelemetry GenAI names (https://github.com/open-telemetry/semantic-conventions-genai, v0.1.0, status Development, so
they may change). The root span has the totals of the request record under `epigram.` names only, so a tool that sums
`gen_ai.usage.*` counts each call once.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import hashlib
import logging
import os
import random
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from epigram.config import OtlpConfig
from epigram.types import Usage

if TYPE_CHECKING:
    import httpx

log = logging.getLogger("epigram.observe.otlp")

QUEUE_MAX = 2048
BATCH_SIZE = 64
FLUSH_INTERVAL_S = 1.0
MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 0.5
RETRY_AFTER_CAP_S = 10.0
REQUEST_TIMEOUT_S = 5.0
RETRYABLE = frozenset({408, 429, 502, 503, 504})
# Non-text string attributes of pipeline spans that may leave the process without include_text.
SAFE_STRING_KEYS = frozenset({"model", "outcome", "key_source", "reason", "route", "method", "error_code"})

_KIND = {"epigram.request": 2, "epigram.model": 3}  # server, client; everything else internal (1)
_STATUS = {"ok": 1, "error": 2}  # anything else (skipped, unset) is 0


def parse_headers(raw: str) -> dict[str, str]:
    """Parse `k=v,k2=v2`. Malformed pairs are skipped. Values are never logged."""
    out: dict[str, str] = {}
    for part in raw.split(","):
        k, sep, v = part.partition("=")
        if sep and k.strip():
            out[k.strip()] = v.strip()
    return out


def traces_url(endpoint: str) -> str:
    base = endpoint.rstrip("/")
    return base if base.endswith("/v1/traces") else base + "/v1/traces"


def _span_id(trace_id: str, index: int) -> str:
    return hashlib.sha256(f"{trace_id}:{index}".encode()).hexdigest()[:16]


def _value(v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}  # 64-bit ints are decimal strings
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)}


def _attrs(span_name: str, attrs: Mapping[str, Any], include_text: bool) -> list[dict[str, Any]]:
    out = []
    for k, v in attrs.items():
        if isinstance(v, str) and not include_text and not (span_name.startswith("epigram.") and k in SAFE_STRING_KEYS):
            continue
        out.append({"key": k, "value": _value(v)})
    return out


def _usage_attrs(usage: Usage, cost: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if usage.tokens_in or usage.tokens_out:  # both 0: a model without tokens
        out.append({"key": "gen_ai.usage.input_tokens", "value": _value(int(usage.tokens_in))})
        out.append({"key": "gen_ai.usage.output_tokens", "value": _value(int(usage.tokens_out))})
    out.append({"key": "epigram.cost_usd", "value": _value(float(cost))})
    if usage.estimated:
        out.append({"key": "epigram.usage_estimated", "value": _value(True)})
    return out


def record_to_spans(record: Mapping[str, Any], include_text: bool = False) -> list[dict[str, Any]]:
    """Convert one event record carrying a `trace` object to OTLP JSON span objects."""
    trace = record["trace"]
    trace_id = str(trace["trace_id"]).lower()
    base_ns = int(record.get("ts") or 0) * 1_000_000  # `ts` is epoch milliseconds
    usage: Mapping[int, tuple[Usage, float]] = getattr(trace, "usage", {})
    spans = []
    for s in trace.get("spans", []):
        i = int(s["i"])
        name = str(s["name"])
        start = base_ns + int(float(s.get("start_ms", 0.0)) * 1_000_000)
        end = start + int(float(s.get("dur_ms", 0.0)) * 1_000_000)
        attrs = _attrs(name, s.get("attrs") or {}, include_text)
        if i in usage:
            attrs += _usage_attrs(*usage[i])
        status = str(s.get("status", "ok"))
        if status not in _STATUS:
            attrs.append({"key": "epigram.status", "value": {"stringValue": status}})
        if i == 0:
            attrs.append({"key": "epigram.spans_dropped", "value": {"intValue": str(int(trace.get("dropped", 0)))}})
            for key in ("route", "method", "status", "error_code", "model"):
                v = record.get(key)
                if isinstance(v, (int, float, bool)) or (isinstance(v, str) and (include_text or key != "error_code")):
                    attrs.append({"key": f"epigram.{key}" if key != "status" else "http.status_code", "value": _value(v)})
            for key, kind in (("tokens_in", int), ("tokens_out", int), ("cost_usd", float)):
                if isinstance(record.get(key), (int, float)):  # AI routes only
                    attrs.append({"key": f"epigram.request.{key}", "value": _value(kind(record[key]))})
            if include_text:
                for key in ("input", "output"):
                    if isinstance(record.get(key), str):
                        attrs.append({"key": f"epigram.{key}", "value": {"stringValue": record[key]}})
        span: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": _span_id(trace_id, i),
            "name": name,
            "kind": _KIND.get(name, 1),
            "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(end),
            "attributes": attrs,
            "status": {"code": _STATUS.get(status, 0)},
        }
        parent = s.get("parent")
        if parent is not None:
            span["parentSpanId"] = _span_id(trace_id, int(parent))
        spans.append(span)
    return spans


def build_payload(records: list[Mapping[str, Any]], include_text: bool = False, service_name: str = "epigram") -> dict:
    spans: list[dict[str, Any]] = []
    for r in records:
        try:
            spans.extend(record_to_spans(r, include_text))
        except Exception:  # noqa: BLE001  (one malformed record must not lose the batch)
            log.warning("trace record skipped: cannot convert to OTLP")
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
                "scopeSpans": [{"scope": {"name": "epigram"}, "spans": spans}],
            }
        ]
    }


class OtlpExporter:
    """Background batch exporter. All methods run on the event loop thread; `submit` never blocks or raises."""

    def __init__(
        self,
        cfg: OtlpConfig,
        *,
        headers: Mapping[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        queue_max: int = QUEUE_MAX,
        batch_size: int = BATCH_SIZE,
        flush_interval_s: float = FLUSH_INTERVAL_S,
        backoff_base_s: float = BACKOFF_BASE_S,
        service_name: str = "epigram",
        on_failure: Callable[[], None] | None = None,
    ):
        self.cfg = cfg
        self._on_failure = on_failure
        self.url = traces_url(cfg.endpoint)
        self._headers = {"Content-Type": "application/json", **(headers or {})}
        self._client = client
        self._own_client = client is None
        self._queue: deque[Mapping[str, Any]] = deque()
        self._queue_max = queue_max
        self._batch_size = batch_size
        self._flush_interval_s = flush_interval_s
        self._backoff_base_s = backoff_base_s
        self._service_name = service_name
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._deadline = float("inf")
        self.exported = 0  # traces accepted by the collector
        self.dropped = 0  # traces dropped: queue full, failed batch, or lost at shutdown
        self.failures = 0  # batches that failed after retries

    # -- hot path ------------------------------------------------------------
    def submit(self, record: Mapping[str, Any]) -> bool:
        """Queue a record that has a `trace`. Returns False when it was not queued (sampled out, full, stopped)."""
        try:
            trace = record.get("trace")
            if not trace or self._stopping:
                return False
            ratio = self.cfg.sample_ratio
            if ratio < 1.0 and (ratio <= 0.0 or int(str(trace["trace_id"])[-16:], 16) / 2**64 >= ratio):
                return False
            if len(self._queue) >= self._queue_max:
                self.dropped += 1
                return False
            self._queue.append(record)
            if len(self._queue) >= self._batch_size:
                self._wake.set()
            return True
        except Exception:  # noqa: BLE001  (contract: never raises into a request)
            self.dropped += 1
            return False

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._task is not None:
            return
        if self._client is None:
            import httpx  # only when traces are exported

            self._client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S)
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self, drain_seconds: float = 5.0) -> None:
        """Flush what is queued within `drain_seconds`, then discard the rest (counted) and close."""
        self._stopping = True
        self._deadline = time.monotonic() + max(0.0, drain_seconds)
        self._wake.set()
        task, self._task = self._task, None
        if task is not None:
            try:
                await asyncio.wait_for(task, max(0.0, drain_seconds) + 0.5)
            except (TimeoutError, Exception):  # noqa: BLE001
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        if self._queue:
            self.dropped += len(self._queue)
            self._queue.clear()
        if self._own_client and self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None

    # -- worker --------------------------------------------------------------
    async def _run(self) -> None:
        while True:
            if not self._queue and not self._stopping:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._flush_interval_s)
                self._wake.clear()
            if not self._queue:
                if self._stopping:
                    return
                continue
            if self._stopping and time.monotonic() >= self._deadline:
                return
            batch = [self._queue.popleft() for _ in range(min(self._batch_size, len(self._queue)))]
            try:
                ok = await self._send(batch)
            except asyncio.CancelledError:
                self.dropped += len(batch)
                raise
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                self.exported += len(batch)
            else:
                self.failures += 1
                self.dropped += len(batch)
                if self._on_failure is not None:
                    with contextlib.suppress(Exception):
                        self._on_failure()

    async def _send(self, batch: list[Mapping[str, Any]]) -> bool:
        import httpx

        assert self._client is not None
        body = build_payload(batch, self.cfg.include_text, self._service_name)
        for attempt in range(MAX_ATTEMPTS):
            delay: float | None = None
            try:
                resp = await self._client.post(self.url, json=body, headers=self._headers)
                if resp.status_code < 300:
                    return True  # includes 200 with partialSuccess: not retried (spec)
                if resp.status_code not in RETRYABLE:
                    log.warning("OTLP export rejected: HTTP %d (not retryable)", resp.status_code)
                    return False
                delay = _retry_after(resp.headers.get("retry-after"))
            except httpx.HTTPError as exc:
                log.warning("OTLP export failed: %s", type(exc).__name__)  # never the URL or headers
            if attempt == MAX_ATTEMPTS - 1:
                break
            wait = delay if delay is not None else self._backoff_base_s * (2**attempt) * (0.5 + random.random() / 2)
            wait = min(wait, RETRY_AFTER_CAP_S)
            if self._stopping and time.monotonic() + wait >= self._deadline:
                break
            await asyncio.sleep(wait)
        log.warning("OTLP export gave up on a batch of %d trace(s)", len(batch))
        return False


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    with contextlib.suppress(Exception):
        when = email.utils.parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    return None


def create_exporter(
    cfg: OtlpConfig, env: Mapping[str, str] | None = None, *, on_failure: Callable[[], None] | None = None
) -> OtlpExporter | None:
    """None when export is off (empty endpoint): nothing is created, no network is touched."""
    if not cfg.endpoint:
        return None
    env = os.environ if env is None else env
    headers = parse_headers(env.get(cfg.headers_env, "")) if cfg.headers_env else {}
    if cfg.headers_env and not headers:
        log.warning("[observe.otlp] headers_env %s is unset or empty; exporting without extra headers", cfg.headers_env)
    return OtlpExporter(cfg, headers=headers, on_failure=on_failure)


class ExportingSink:
    """Wraps the pipeline's event sink: every record with a `trace` is also offered to the exporter."""

    def __init__(self, inner: Any, exporter: OtlpExporter):
        self._inner = inner
        self._exporter = exporter

    def write(self, record: dict[str, Any]) -> None:
        self._inner.write(record)
        if "trace" in record:
            self._exporter.submit(record)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


__all__: list[str] = ["ExportingSink", "OtlpExporter", "build_payload", "create_exporter", "record_to_spans"]
