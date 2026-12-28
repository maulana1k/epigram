"""`/metrics` through the real app carries every metric series, with bounded route labels."""

from __future__ import annotations

from pathlib import Path

from _harness import BASE_TOML, CHAT_ROUTE, chat_body, write_app
from epigram import Epigram
from epigram.runtime.auth import create_key
from starlette.testclient import TestClient

PLAN_SERIES = (
    "epigram_model_requests_total",
    "epigram_model_latency_seconds",
    "epigram_ttft_seconds",
    "epigram_errors_total",
    "epigram_policy_rejections_total",
    "epigram_fallbacks_total",
    "epigram_pii_redactions_total",
    "epigram_trace_spans_dropped_total",
    "epigram_otlp_export_failures_total",
    "epigram_model_key_source_total",
    "epigram_batch_size",
    "epigram_queue_seconds",
    "epigram_cache_requests_total",
    "epigram_cache_saved_usd_total",
    "epigram_job_runs_total",
    "epigram_webhook_deliveries_total",
)  # epigram_jobs{state} is a scrape-time collector registered by the M6 job runner


def _app(tmp_path: Path) -> Epigram:
    return Epigram(write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE}), profile="test")


def test_series_present(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        raw, _ = client.portal.call(create_key, app.store, "acme", "admin")
        h = {"Authorization": f"Bearer {raw}"}
        assert client.post("/chat", json=chat_body(), headers=h).status_code == 200
        text = client.get("/metrics", headers=h).text
    for name in PLAN_SERIES:
        assert f"# TYPE {name} " in text, name
    assert "# TYPE epigram_request_latency_seconds histogram" in text
    assert 'epigram_requests_total{route="/chat",status="200"} 1' in text


def test_route_label_not_raw_path(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        raw, _ = client.portal.call(create_key, app.store, "acme", "admin")
        h = {"Authorization": f"Bearer {raw}"}
        for i in range(20):
            client.get(f"/no/such/path/{i}", headers=h)
        text = client.get("/metrics", headers=h).text
    assert "/no/such/path/" not in text
    assert text.count("epigram_requests_total{") <= 10
