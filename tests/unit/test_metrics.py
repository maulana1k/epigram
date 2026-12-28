"""Metrics registry, histogram exposition, label cardinality cap, exposition format."""

from __future__ import annotations

import re

from epigram.runtime.metrics import BATCH_BUCKETS, LATENCY_BUCKETS, MAX_SERIES, Metrics

SAMPLE = re.compile(
    r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{([a-zA-Z_][a-zA-Z0-9_]*="([^"\\\n]|\\.)*"(,|(?=\})))*\})? '
    r"(-?\d+(\.\d+)?(e[+-]?\d+)?|\+Inf|-Inf|NaN)$"
)


def test_histogram_exposition():
    m = Metrics()
    h = m.register_histogram("t_hist_seconds", "Test.", (0.1, 1.0), ("model",))
    h.observe(0.05, "a")
    h.observe(0.5, "a")
    h.observe(5.0, "a")
    lines = m.render().splitlines()
    assert "# TYPE t_hist_seconds histogram" in lines
    assert 't_hist_seconds_bucket{model="a",le="0.1"} 1' in lines
    assert 't_hist_seconds_bucket{model="a",le="1.0"} 2' in lines
    assert 't_hist_seconds_bucket{model="a",le="+Inf"} 3' in lines
    assert 't_hist_seconds_count{model="a"} 3' in lines
    assert 't_hist_seconds_sum{model="a"} 5.55' in lines


def test_plan_series_registered_with_buckets():
    m = Metrics()
    assert m.histogram("epigram_model_latency_seconds").buckets == LATENCY_BUCKETS
    assert m.histogram("epigram_ttft_seconds").buckets == LATENCY_BUCKETS
    assert m.histogram("epigram_batch_size").buckets == BATCH_BUCKETS
    m.inc("epigram_fallbacks_total", "/chat", "fast", "backup")
    m.inc("epigram_pii_redactions_total", "email", n=3)
    m.inc("epigram_trace_spans_dropped_total")
    text = m.render()
    assert 'epigram_fallbacks_total{route="/chat",from_model="fast",to_model="backup"} 1' in text
    assert 'epigram_pii_redactions_total{kind="email"} 3' in text
    assert "epigram_trace_spans_dropped_total 1" in text
    assert "epigram_otlp_export_failures_total 0" in text  # label-less counters read 0 from the first scrape


def test_label_cardinality_capped():
    m = Metrics(max_series=50)
    for i in range(500):
        m.inc("epigram_errors_total", f"/raw/{i}", "F404")
        m.observe("epigram_model_latency_seconds", 0.1, f"model-{i}")
    errors = m.counter("epigram_errors_total")
    assert len(errors.values) == 51  # 50 distinct plus the `other` fold
    assert errors.values[("other", "other")] == 450
    assert len(m.histogram("epigram_model_latency_seconds").values) == 51
    text = m.render()
    assert 'epigram_errors_total{route="other",code="other"} 450' in text
    assert text.count("epigram_errors_total{") == 51
    assert MAX_SERIES == 1000
    # An existing series keeps counting after the cap is hit.
    m.inc("epigram_errors_total", "/raw/0", "F404")
    assert errors.values[("/raw/0", "F404")] == 2


def test_exposition_format_valid():
    m = Metrics()
    m.observe_request('/a"b\\c\nd', 200, 0.01)
    m.add_tokens("fast", 3, 4)
    m.add_cost("fast", 0.000123)
    m.inc("epigram_model_requests_total", "fast", "ok", "false")
    m.observe("epigram_ttft_seconds", 0.2, "fast")
    m.register_collector("epigram_active_streams", "gauge", "Streams.", lambda: [({}, 2)])
    text = m.render()
    assert text.endswith("\n")
    helps, types = set(), set()
    for line in text.splitlines():
        if line.startswith("# HELP "):
            name = line.split()[2]
            assert name not in helps, f"duplicate HELP {name}"
            helps.add(name)
        elif line.startswith("# TYPE "):
            _, _, name, kind = line.split()
            assert kind in ("counter", "gauge", "histogram")
            assert name not in types
            types.add(name)
        else:
            assert SAMPLE.match(line), line
    assert helps == types
    assert 'epigram_requests_total{route="/a\\"b\\\\c\\nd",status="200"} 1' in text.splitlines()


def test_buckets_cumulative_and_sorted():
    m = Metrics()
    for v in (0.001, 0.2, 100.0):
        m.observe("epigram_request_latency_seconds", v, "/x")
    counts = [
        int(line.rsplit(" ", 1)[1])
        for line in m.render().splitlines()
        if line.startswith('epigram_request_latency_seconds_bucket{route="/x"')
    ]
    assert counts == sorted(counts) and counts[-1] == 3 and len(counts) == len(LATENCY_BUCKETS) + 1
