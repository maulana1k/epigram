"""In-process metrics with hand-written Prometheus text exposition (no client library).

Counters and histograms are preregistered families; `register_counter` and `register_histogram` add more.
Record with `metrics.inc(name, *label_values, n=1)` and `metrics.observe(name, value, *label_values)`, or keep the
handle from `counter(name)` / `histogram(name)`. Label values are positional, in the family's label order. Label
cardinality is bounded: each family holds at most `MAX_SERIES` label sets, extra ones fold into `other`. Callers pass
route templates and model names, never raw paths or tenant ids. Other components add scrape-time series with
`register_collector` (active streams, dropped records, engine gauges, jobs).
"""

from __future__ import annotations

import bisect
import logging
import math
from collections.abc import Callable, Iterable
from typing import Any, Literal

log = logging.getLogger("epigram.metrics")

LATENCY_BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)
BATCH_BUCKETS: tuple[float, ...] = (1, 2, 4, 8, 16, 32, 64)
CHECK_BUCKETS: tuple[float, ...] = (0.00005, 0.0001, 0.00025, 0.0005, 0.001, 0.005, 0.025, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)
HOLDBACK_BUCKETS: tuple[float, ...] = (0, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096)
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

Labels = dict[str, str]
Samples = Iterable[tuple[Labels, float]]
Kind = Literal["counter", "gauge"]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _escape_help(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n")


def _labels(labels: Labels | tuple[tuple[str, str], ...]) -> str:
    items = labels.items() if isinstance(labels, dict) else labels
    inner = ",".join(f'{k}="{_escape(str(v))}"' for k, v in items)
    return "{" + inner + "}" if inner else ""


def _num(v: float) -> str:
    if math.isinf(v):
        return "+Inf" if v > 0 else "-Inf"
    if math.isnan(v):
        return "NaN"
    if float(v).is_integer() and abs(v) < 1e15:
        return str(int(v))
    return repr(float(v))


OVERFLOW = "other"
MAX_SERIES = 1000  # per family; label sets beyond this fold into one `other` series


class _Family:
    """One labelled series family. Recording is a dict update on the event loop thread: no locks, no awaits."""

    __slots__ = ("help", "labels", "max_series", "name", "overflowed", "values")

    def __init__(self, name: str, help: str, labels: tuple[str, ...], max_series: int) -> None:
        self.name, self.help, self.labels, self.max_series = name, help, labels, max_series
        self.values: dict[tuple[str, ...], Any] = {}
        self.overflowed = False

    def _slot(self, key: tuple[str, ...]) -> tuple[str, ...]:
        if key in self.values or len(self.values) < self.max_series:
            return key
        if not self.overflowed:
            self.overflowed = True
            log.warning(
                "metric %s reached %d series; further label sets are folded into %r",
                self.name,
                self.max_series,
                OVERFLOW,
            )
        return (OVERFLOW,) * len(self.labels)


class Counter(_Family):
    __slots__ = ()

    def inc(self, *label_values: str, n: float = 1) -> None:
        k = self._slot(label_values)
        self.values[k] = self.values.get(k, 0) + n


class _Hist:
    __slots__ = ("counts", "sum")

    def __init__(self, n: int) -> None:
        self.counts = [0] * (n + 1)  # last slot is +Inf
        self.sum = 0.0


class Histogram(_Family):
    __slots__ = ("buckets",)

    def __init__(self, name: str, help: str, buckets: tuple[float, ...], labels: tuple[str, ...], max_series: int):
        super().__init__(name, help, labels, max_series)
        self.buckets = buckets

    def observe(self, value: float, *label_values: str) -> None:
        k = self._slot(label_values)
        h = self.values.get(k)
        if h is None:
            h = self.values[k] = _Hist(len(self.buckets))
        h.counts[bisect.bisect_left(self.buckets, value)] += 1
        h.sum += value


# Every series (name, help, labels), declared here so call sites only record.
_COUNTERS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("epigram_requests_total", "Requests handled, by route template and HTTP status.", ("route", "status")),
    ("epigram_tokens_total", "Model tokens, by served model and direction (in, out).", ("model", "direction")),
    ("epigram_cost_usd_total", "Model cost in US dollars, by served model.", ("model",)),
    ("epigram_model_requests_total",
     "Model attempts, by model, outcome and canary (true: the request was routed to a model's canary).",
     ("model", "outcome", "canary")),
    ("epigram_errors_total", "Errors returned, by route template and epigram code.", ("route", "code")),
    ("epigram_policy_rejections_total", "Requests rejected by policy, by route and reason.", ("route", "reason")),
    ("epigram_fallbacks_total", "Fallbacks taken, by route and model pair.", ("route", "from_model", "to_model")),
    ("epigram_pii_redactions_total", "PII spans redacted, by kind.", ("kind",)),
    ("epigram_trace_spans_dropped_total", "Trace spans dropped (buffer full).", ()),
    ("epigram_otlp_export_failures_total", "Failed OTLP export attempts.", ()),
    ("epigram_model_key_source_total", "Model requests by key source (app, tenant).", ("model", "key_source")),
    ("epigram_cache_requests_total", "Cache lookups, by route and result.", ("route", "result")),
    ("epigram_cache_saved_usd_total", "Estimated cost saved by cache hits, by route.", ("route",)),
    ("epigram_job_runs_total", "Job runs, by job and outcome.", ("job", "outcome")),
    ("epigram_webhook_deliveries_total", "Webhook deliveries, by outcome.", ("outcome",)),
    ("epigram_guard_actions_total", "Guard actions, by route, side (input, output) and action.", ("route", "side", "action")),
    ("epigram_guard_checks_total",
     "Guard checks that ran, by route, side, check and action (pass, mask, strip, block, would_block, error).", ("route", "side", "check", "action")),
    ("epigram_guard_errors_total", "Guard checks that could not run, by check.", ("check",)),
    ("epigram_schema_failures_total", "Outputs that failed the route schema, by route and model.", ("route", "model")),
)
_HISTOGRAMS: tuple[tuple[str, str, tuple[float, ...], tuple[str, ...]], ...] = (
    ("epigram_request_latency_seconds", "Request latency in seconds, by route template.", LATENCY_BUCKETS, ("route",)),
    ("epigram_model_latency_seconds", "Model attempt latency in seconds, by model.", LATENCY_BUCKETS, ("model",)),
    ("epigram_ttft_seconds", "Time to first token in seconds, by model.", LATENCY_BUCKETS, ("model",)),
    ("epigram_queue_seconds", "Time waiting in the engine batch queue, by model.", LATENCY_BUCKETS, ("model",)),
    ("epigram_batch_size", "Items per engine batch, by model.", BATCH_BUCKETS, ("model",)),
    ("epigram_guard_holdback_bytes", "Most output bytes held back at once by the output guards, per stream, by route.",
     HOLDBACK_BUCKETS, ("route",)),
    ("epigram_guard_check_seconds", "Time one guard check took in seconds, by check (input checks and the classifier).",
     CHECK_BUCKETS, ("check",)),
)


class Metrics:
    def __init__(self, max_series: int = MAX_SERIES) -> None:
        self._max_series = max_series
        self._counters: dict[str, Counter] = {}
        self._histograms: dict[str, Histogram] = {}
        self._collectors: list[tuple[str, Kind, str, Callable[[], Samples]]] = []
        for name, help, labels in _COUNTERS:
            self.register_counter(name, help, labels)
        for name, help, buckets, labels in _HISTOGRAMS:
            self.register_histogram(name, help, buckets, labels)
        self._requests = self._counters["epigram_requests_total"]
        self._tokens = self._counters["epigram_tokens_total"]
        self._cost = self._counters["epigram_cost_usd_total"]
        self._latency = self._histograms["epigram_request_latency_seconds"]

    # -- registration -------------------------------------------------
    def register_counter(self, name: str, help: str, labels: Iterable[str] = ()) -> Counter:
        c = self._counters[name] = Counter(name, help, tuple(labels), self._max_series)
        return c

    def register_histogram(
        self, name: str, help: str, buckets: Iterable[float], labels: Iterable[str] = ()
    ) -> Histogram:
        h = self._histograms[name] = Histogram(name, help, tuple(sorted(buckets)), tuple(labels), self._max_series)
        return h

    def counter(self, name: str) -> Counter:
        return self._counters[name]

    def histogram(self, name: str) -> Histogram:
        return self._histograms[name]

    # -- recording (event loop thread) --------------------------------
    def inc(self, name: str, *label_values: str, n: float = 1) -> None:
        self._counters[name].inc(*label_values, n=n)

    def observe(self, name: str, value: float, *label_values: str) -> None:
        self._histograms[name].observe(value, *label_values)

    def observe_request(self, route: str, status: int, latency_s: float) -> None:
        self._requests.inc(route, str(status))
        self._latency.observe(latency_s, route)

    def add_tokens(self, model: str, tokens_in: int, tokens_out: int) -> None:
        self._tokens.inc(model, "in", n=tokens_in)
        self._tokens.inc(model, "out", n=tokens_out)

    def add_cost(self, model: str, usd: float) -> None:
        self._cost.inc(model, n=usd)

    def register_collector(self, name: str, kind: Kind, help: str, fn: Callable[[], Samples]) -> None:
        """Add a series computed at scrape time. `fn` returns `(labels, value)` pairs."""
        self._collectors.append((name, kind, help, fn))

    # -- exposition ---------------------------------------------------
    def render(self) -> str:
        out: list[str] = []

        def family(name: str, kind: str, help: str) -> None:
            out.append(f"# HELP {name} {_escape_help(help)}")
            out.append(f"# TYPE {name} {kind}")

        for c in self._counters.values():
            family(c.name, "counter", c.help)
            items = sorted(c.values.items()) or ([((), 0)] if not c.labels else [])
            for key, v in items:
                out.append(f"{c.name}{_labels(tuple(zip(c.labels, key, strict=True)))} {_num(v)}")

        for h in self._histograms.values():
            family(h.name, "histogram", h.help)
            for key, hist in sorted(h.values.items()):
                base = tuple(zip(h.labels, key, strict=True))
                cumulative = 0
                for bound, count in zip((*h.buckets, math.inf), hist.counts, strict=True):
                    cumulative += count
                    le = "+Inf" if math.isinf(bound) else repr(float(bound))
                    out.append(f"{h.name}_bucket{_labels((*base, ('le', le)))} {cumulative}")
                out.append(f"{h.name}_sum{_labels(base)} {_num(hist.sum)}")
                out.append(f"{h.name}_count{_labels(base)} {cumulative}")

        for name, kind, help, fn in self._collectors:
            try:
                samples = list(fn())
            except Exception:
                log.exception("metrics collector %s failed", name)
                continue
            family(name, kind, help)
            for labels, value in samples:
                out.append(f"{name}{_labels(labels)} {_num(value)}")
        return "\n".join(out) + "\n"
