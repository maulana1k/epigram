"""OTLP/HTTP JSON trace export (opt-in), exporter wiring in the app. Local HTTP receiver only, no external network."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, write_app
from epigram import Epigram, StartupError
from epigram.config import OtlpConfig
from epigram.observe.otlp import OtlpExporter, create_exporter, record_to_spans
from epigram.runtime.auth import create_key
from starlette.testclient import TestClient

TID = "0af7651916cd43dd8448eb211c80319c"


def record(i: int = 0, **extra) -> dict:
    return {
        "request_id": f"req_{i}", "ts": 1_700_000_000_000 + i, "route": "/chat", "method": "POST", "status": 200,
        "error_code": None, "model": "fast", "input": "SECRET-PROMPT-TEXT", "output": "SECRET-OUTPUT-TEXT",
        "trace": {"trace_id": f"{i:032x}" if i else TID, "dropped": 2, "spans": [
            {"i": 0, "parent": None, "name": "epigram.request", "start_ms": 0.0, "dur_ms": 12.5, "status": "ok", "attrs": {}},
            {"i": 1, "parent": 0, "name": "epigram.model", "start_ms": 1.0, "dur_ms": 9.0, "status": "ok",
             "attrs": {"model": "fast", "attempt": 1, "outcome": "ok", "ttft_ms": 3.5}},
            {"i": 2, "parent": 0, "name": "rerank", "start_ms": 2.0, "dur_ms": 1.0, "status": "error",
             "attrs": {"query": "SECRET-ATTR-TEXT", "n": 3, "flag": True}},
            {"i": 3, "parent": 0, "name": "epigram.policy", "start_ms": 0.5, "dur_ms": 0.0, "status": "skipped",
             "attrs": {"reason": "unsafe_no_policy"}}]},
        **extra,
    }


class Collector:
    """Local OTLP receiver. `status` sequence is consumed per request (last one repeats); `delay` slows every reply."""

    def __init__(self, statuses=(200,), delay=0.0):
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("content-length", 0))
                body = self.rfile.read(n)
                time.sleep(delay)
                idx = min(len(outer.requests), len(statuses) - 1)
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": json.loads(body)})
                self.send_response(statuses[idx])
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def spans(self) -> list[dict]:
        return [s for r in self.requests for rs in r["body"]["resourceSpans"] for ss in rs["scopeSpans"] for s in ss["spans"]]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def collector():
    made = []

    def make(**kw):
        c = Collector(**kw)
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


def attr(span: dict, key: str):
    for a in span["attributes"]:
        if a["key"] == key:
            return a["value"]
    return None


async def run_exporter(url, records, *, include_text=False, drain=5.0, **kw):
    ex = OtlpExporter(OtlpConfig(endpoint=url, include_text=include_text), flush_interval_s=0.05, backoff_base_s=0.01, **kw)
    ex.start()
    for r in records:
        ex.submit(r)
    await ex.stop(drain)
    return ex


def test_exports_to_fake_collector(collector):
    c = collector()
    ex = asyncio.run(run_exporter(c.url, [record(1)]))
    assert ex.exported == 1 and ex.dropped == 0
    req = c.requests[0]
    assert req["path"] == "/v1/traces" and req["headers"]["Content-Type"] == "application/json"
    spans = c.spans()
    assert len(spans) == 4
    root = next(s for s in spans if s["name"] == "epigram.request")
    assert root["traceId"] == f"{1:032x}" and len(root["spanId"]) == 16 and "parentSpanId" not in root
    assert root["kind"] == 2 and root["status"] == {"code": 1}
    assert root["startTimeUnixNano"] == str(1_700_000_000_001 * 1_000_000)  # 64-bit ints are strings
    assert root["endTimeUnixNano"] == str(1_700_000_000_001 * 1_000_000 + 12_500_000)
    model = next(s for s in spans if s["name"] == "epigram.model")
    assert model["parentSpanId"] == root["spanId"] and model["kind"] == 3
    assert attr(model, "attempt") == {"intValue": "1"} and attr(model, "ttft_ms") == {"doubleValue": 3.5}
    assert attr(model, "model") == {"stringValue": "fast"}
    custom = next(s for s in spans if s["name"] == "rerank")
    assert custom["status"] == {"code": 2} and attr(custom, "flag") == {"boolValue": True}
    skipped = next(s for s in spans if s["name"] == "epigram.policy")
    assert skipped["status"] == {"code": 0} and attr(skipped, "epigram.status") == {"stringValue": "skipped"}
    assert attr(root, "epigram.spans_dropped") == {"intValue": "2"}


def test_no_text_by_default(collector):
    c = collector()
    asyncio.run(run_exporter(c.url, [record(1)]))
    raw = json.dumps(c.requests[0]["body"])
    assert "SECRET-" not in raw
    c2 = collector()
    asyncio.run(run_exporter(c2.url, [record(1)], include_text=True))
    raw2 = json.dumps(c2.requests[0]["body"])
    assert "SECRET-PROMPT-TEXT" in raw2 and "SECRET-ATTR-TEXT" in raw2


def test_export_batches_and_flushes_on_shutdown(collector):
    c = collector()
    ex = asyncio.run(run_exporter(c.url, [record(i) for i in range(1, 151)], batch_size=64))
    assert ex.exported == 150 and ex.dropped == 0
    assert len(c.requests) >= 3 and all(len(r["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]) <= 64 * 4 for r in c.requests)
    assert len(c.spans()) == 150 * 4


def test_flush_on_shutdown_before_interval(collector):
    c = collector()

    async def go():
        ex = OtlpExporter(OtlpConfig(endpoint=c.url), flush_interval_s=30.0)
        ex.start()
        ex.submit(record(1))
        await asyncio.sleep(0)
        await ex.stop(5.0)
        return ex

    assert asyncio.run(go()).exported == 1 and len(c.requests) == 1


def test_retry_503_then_success_and_400_not_retried(collector):
    c = collector(statuses=(503, 503, 200))
    ex = asyncio.run(run_exporter(c.url, [record(1)]))
    assert len(c.requests) == 3 and ex.exported == 1 and ex.failures == 0
    bad = collector(statuses=(400,))
    ex2 = asyncio.run(run_exporter(bad.url, [record(1)]))
    assert len(bad.requests) == 1 and ex2.failures == 1 and ex2.dropped == 1 and ex2.exported == 0


def test_exporter_never_blocks_requests(collector):
    slow = collector(delay=1.5)

    async def go(url):
        ex = OtlpExporter(OtlpConfig(endpoint=url), flush_interval_s=0.05)
        ex.start()
        t0 = time.perf_counter()
        for i in range(1, 1500):
            ex.submit(record(i))
            if i % 100 == 0:
                await asyncio.sleep(0)
        elapsed = time.perf_counter() - t0
        await ex.stop(0.2)  # shutdown is bounded by drain_seconds even with a stuck collector
        return elapsed, ex

    for url in (slow.url, closed_port_url()):
        t0 = time.perf_counter()
        elapsed, ex = asyncio.run(go(url))
        assert elapsed < 1.0  # submit never waits for the collector
        assert time.perf_counter() - t0 < 3.0
        assert ex.exported == 0


def test_queue_bounded_drops_counted():
    ex = OtlpExporter(OtlpConfig(endpoint="http://127.0.0.1:9"), queue_max=10)  # never started: nothing drains
    results = [ex.submit(record(i)) for i in range(1, 26)]
    assert results.count(True) == 10 and ex.dropped == 15 and len(ex._queue) == 10
    ex.submit({"no": "trace"})  # records without a trace are ignored, not counted
    assert ex.dropped == 15


def test_sampling_ratio():
    never = OtlpExporter(OtlpConfig(endpoint="http://x", sample_ratio=0.0))
    assert not never.submit(record(1))
    half = OtlpExporter(OtlpConfig(endpoint="http://x", sample_ratio=0.5))
    import hashlib

    def rec(i):
        r = record(i)
        r["trace"]["trace_id"] = hashlib.sha256(str(i).encode()).hexdigest()[:32]  # ids are random in real use
        return r

    taken = sum(half.submit(rec(i)) for i in range(1, 400))
    assert 100 < taken < 300


def test_headers_from_env_not_logged(collector, caplog):
    c = collector()
    cfg = OtlpConfig(endpoint=c.url, headers_env="OTLP_H")
    ex = create_exporter(cfg, {"OTLP_H": "authorization=Bearer test-token-not-real,x-team=a"})
    assert ex is not None

    async def go():
        ex.start()
        ex.submit(record(1))
        await ex.stop(5)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(go())
    assert c.requests[0]["headers"]["authorization"] == "Bearer test-token-not-real"
    assert "test-token-not-real" not in caplog.text


def test_record_to_spans_pure():
    spans = record_to_spans(record(1))
    assert {s["name"] for s in spans} == {"epigram.request", "epigram.model", "rerank", "epigram.policy"}


# -- app wiring --------------------------------------------------------------------------------------------------

def make_app(tmp_path, otlp: str = "") -> Epigram:
    root = write_app(tmp_path / "proj", BASE_TOML + otlp, {"app/routes/chat.py": CHAT_ROUTE})
    return Epigram(root, profile="test")


def test_disabled_by_default_no_network(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    calls: list[object] = []
    real = socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", lambda self, addr: calls.append(addr) or real(self, addr))
    with TestClient(app.asgi()):
        assert app.exporter is None
        assert type(app.pipeline.sink).__name__ == "EvlogSink"  # no wrapper, no queue, no task
    assert calls == []


test_off_by_default_no_network = test_disabled_by_default_no_network


def test_app_exports_through_wired_sink_and_flushes_on_shutdown(tmp_path, collector):
    c = collector()
    app = make_app(tmp_path, f'\n[observe.otlp]\nendpoint = "{c.url}"\n')
    with TestClient(app.asgi()):
        assert app.exporter is not None
        app.pipeline.sink.write(record(1))  # what the pipeline does with a finished request record (it carries `trace`)
        assert app.sink.written == 1
    assert len(c.spans()) == 4  # flushed at shutdown
    assert app.exporter is None


def test_failure_never_changes_response(tmp_path):
    app = make_app(tmp_path, f'\n[observe.otlp]\nendpoint = "{closed_port_url()}"\n')
    with TestClient(app.asgi()) as client:
        key = client.portal.call(create_key, app.store, "acme", "api")[0]
        t0 = time.perf_counter()
        for _ in range(3):
            r = client.post("/chat", json=chat_body(), headers={"authorization": f"Bearer {key}"})
            assert r.status_code == 200
            app.pipeline.sink.write(record(1))
        assert time.perf_counter() - t0 < 2.0


def test_f805_warning_when_include_text(tmp_path, caplog, collector):
    c = collector()
    app = make_app(tmp_path, f'\n[observe.otlp]\nendpoint = "{c.url}"\ninclude_text = true\n')
    handler = logging.Handler()
    seen: list[str] = []
    handler.emit = lambda r: seen.append(r.getMessage())  # type: ignore[method-assign]
    lg = logging.getLogger("epigram.app")  # attach directly: other tests may disable propagation to the root logger
    lg.addHandler(handler)
    old_level = lg.level
    lg.setLevel(logging.WARNING)  # in-process CLI tests leave the `epigram` logger at ERROR
    try:
        with TestClient(app.asgi()):
            pass
    finally:
        lg.removeHandler(handler)
        lg.setLevel(old_level)
    assert any("F805" in m for m in seen)


# -- lock and keyring seams (the real lock and keyring APIs are connected behind these two functions) ---------------------------

class FakeLock:
    released = 0

    def release(self):
        FakeLock.released += 1


def test_lock_taken_at_startup_and_released(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr("epigram.app._acquire_data_lock", lambda cfg: seen.append(cfg) or FakeLock())
    FakeLock.released = 0
    app = make_app(tmp_path)
    with TestClient(app.asgi()):
        assert len(seen) == 1
    assert FakeLock.released == 1


def test_lock_refused_aborts_startup_and_closes_resources(tmp_path, monkeypatch):
    def refuse(cfg):
        raise StartupError("data directory is in use by a running server (F904)")

    monkeypatch.setattr("epigram.app._acquire_data_lock", refuse)
    app = make_app(tmp_path)
    with pytest.raises(StartupError, match="F904"), TestClient(app.asgi()):
        pass
    assert app.store is None and not app.started


def test_keyring_failure_aborts_startup(tmp_path, monkeypatch):
    def bad(cfg):
        raise StartupError("tenant keys are used but the master key variable is not set (F108)")

    monkeypatch.setattr("epigram.app._check_keyring", bad)
    with pytest.raises(StartupError, match="F108"), TestClient(make_app(tmp_path).asgi()):
        pass


def test_keyring_checked_only_with_tenant_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("EPIGRAM_MASTER_KEY", raising=False)
    with TestClient(make_app(tmp_path / "a").asgi()):  # key_source = "env": no keyring needed
        pass
    pytest.importorskip("cryptography")
    root = write_app(
        tmp_path / "b" / "proj", BASE_TOML.replace('provider = "mock"', 'provider = "mock"', 1) + "", {"app/routes/chat.py": CHAT_ROUTE}
    )
    from epigram.app import _check_keyring
    from epigram.config import load_config

    cfg = load_config(root, "test")
    cfg.models["fast"] = cfg.models["fast"].model_copy(update={"key_source": "tenant"})
    with pytest.raises(StartupError, match="F108"):
        _check_keyring(cfg)


def test_lock_taken_at_startup_refused_by_purge_and_released(tmp_path):
    from epigram.storage import data_dir
    from epigram.storage.lock import DataDirInUse, acquire_exclusive, acquire_server

    app = make_app(tmp_path)
    with TestClient(app.asgi()):
        with pytest.raises(DataDirInUse) as info:  # purge side: refused while the server runs
            acquire_exclusive(data_dir(app.config))
        assert info.value.diagnostic.code == "F904"
        with pytest.raises(DataDirInUse):  # a second server on the same data directory is refused too
            acquire_server(data_dir(app.config))
    acquire_exclusive(data_dir(app.config)).release()  # shutdown released it


def test_server_refuses_to_start_during_purge(tmp_path):
    from epigram.storage import data_dir
    from epigram.storage.lock import acquire_exclusive

    app = make_app(tmp_path)
    with acquire_exclusive(data_dir(app.config)):
        with pytest.raises(StartupError, match="F904") as info, TestClient(app.asgi()):
            pass
        assert info.value.diagnostic.code == "F904"
    assert app.store is None
