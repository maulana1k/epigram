"""Epigram app assembly, built-in endpoints, metrics, lifecycle (real SQLite + evlog under tmp_path)."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, parse_sse, write_app
from epigram import Chat, Context, Epigram, StartupError, chat, stream
from epigram.runtime.auth import create_key
from starlette.applications import Starlette
from starlette.testclient import TestClient

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "apps"
MOCK_TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
"""


def copy_fixture(name: str, dest: Path, toml: str | None = None) -> Path:
    shutil.copytree(FIXTURES / name, dest, ignore=shutil.ignore_patterns("__pycache__"))
    if toml is not None:
        (dest / "epigram.toml").write_text(toml, encoding="utf-8")
    return dest


def chat_app(tmp_path: Path, extra: str = "") -> Path:
    return write_app(tmp_path / "proj", BASE_TOML + extra, {"app/routes/chat.py": CHAT_ROUTE})


def make_key(client: TestClient, app: Epigram, scope: str = "api") -> str:
    raw, _ = client.portal.call(create_key, app.store, "acme", scope)
    return raw


def test_app_builds_from_fixture(tmp_path):
    # Without epigram.toml the fixture's AI route names an undefined model: startup error naming the file.
    bare = copy_fixture("basic", tmp_path / "bare")
    with pytest.raises(StartupError, match=r"ai\.py.*'fast'"):
        Epigram(bare, profile="test").asgi()

    root = copy_fixture("basic", tmp_path / "basic", MOCK_TOML)
    app = Epigram(root, profile="test")
    built = app.asgi()
    assert isinstance(built, Starlette) and app.asgi() is built
    paths = {(r.path, m) for r in built.routes for m in (r.methods or [])}
    for expected in [
        ("/", "GET"), ("/ai", "POST"), ("/chat", "GET"), ("/chat", "POST"), ("/orders/{order_id}", "GET"),
        ("/orders/nested/deep", "GET"), ("/healthz", "GET"), ("/readyz", "GET"), ("/metrics", "GET"),
    ]:
        assert expected in paths, expected
    with TestClient(app) as client:  # Epigram itself is the ASGI callable
        key = make_key(client, app)
        h = {"Authorization": f"Bearer {key}"}
        assert client.get("/orders/42", headers=h).json() == {"order_id": 42}
        r = client.post("/ai", json=chat_body(), headers=h)
        assert [e for e, _ in parse_sse(r.text)] == ["delta", "done"]
        assert client.get("/", headers=h).json() == {"ok": True}
    assert (root / "epigram-data" / "metadata.db").exists()
    assert (root / "epigram-data" / "events").is_dir()


def test_healthz(tmp_path):
    app = Epigram(chat_app(tmp_path), profile="test")
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200 and r.json() == {"status": "ok"}
        assert r.headers["x-request-id"]
        missing = client.get("/nope")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"
        assert missing.json()["error"]["request_id"] == missing.headers["x-request-id"]


def test_readyz_ok(tmp_path):
    app = Epigram(chat_app(tmp_path), profile="test")
    with TestClient(app) as client:
        r = client.get("/readyz")
    assert r.status_code == 200 and r.json() == {"status": "ready"}


def test_readyz_503_when_storage_unwritable(tmp_path):
    app = Epigram(chat_app(tmp_path), profile="test")
    data = app.root / "epigram-data"
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        os.chmod(data, stat.S_IRUSR | stat.S_IXUSR)
        try:
            r = client.get("/readyz")
        finally:
            os.chmod(data, stat.S_IRWXU)
    assert r.status_code == 503
    assert r.json()["status"] == "not_ready"
    assert any(reason.startswith("storage not writable") for reason in r.json()["reasons"])

    # A route whose primary model is not loaded is not ready.
    local = """
[models.local]
provider = "local"
path = "models/x.gguf"
price_in_per_mtok = 0
price_out_per_mtok = 0
"""
    route = CHAT_ROUTE.replace('model="fast"', 'model="local"')
    root = write_app(tmp_path / "local", BASE_TOML + local, {"app/routes/chat.py": route})
    app2 = Epigram(root, profile="test")
    with TestClient(app2) as client:
        r = client.get("/readyz")
        assert app2.registry.status()["local"]["loaded"] is False
        assert app2.registry.status()["fast"] == {"loaded": True, "error": None}
    assert r.status_code == 503
    assert any(reason.startswith("model local not loaded") for reason in r.json()["reasons"])


def test_metrics_requires_admin(tmp_path):
    app = Epigram(chat_app(tmp_path), profile="test")
    with TestClient(app) as client:
        api = make_key(client, app)
        admin = make_key(client, app, "admin")
        none = client.get("/metrics")
        forbidden = client.get("/metrics", headers={"Authorization": f"Bearer {api}"})
        ok = client.get("/metrics", headers={"Authorization": f"Bearer {admin}"})
    assert none.status_code == 401 and none.json()["error"]["code"] == "unauthorized"
    assert forbidden.status_code == 403 and forbidden.json()["error"]["code"] == "forbidden"
    assert ok.status_code == 200
    for r in (none, forbidden, ok):
        assert r.headers["x-request-id"]


def test_metrics_exposition_format(tmp_path):
    app = Epigram(chat_app(tmp_path), profile="test")
    with TestClient(app) as client:
        admin = make_key(client, app, "admin")
        h = {"Authorization": f"Bearer {admin}"}
        assert client.post("/chat", json=chat_body(), headers=h).status_code == 200
        client.post("/chat", json=chat_body())  # 401
        r = client.get("/metrics", headers=h)
    assert r.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
    text = r.text
    assert text.endswith("\n")
    lines = text.splitlines()
    assert "# TYPE epigram_requests_total counter" in lines
    assert 'epigram_requests_total{route="/chat",status="200"} 1' in lines
    assert 'epigram_requests_total{route="/chat",status="401"} 1' in lines
    assert 'epigram_tokens_total{model="fast",direction="out"} 3' in lines
    assert any(line.startswith('epigram_cost_usd_total{model="fast"} ') for line in lines)
    assert "# TYPE epigram_request_latency_seconds histogram" in lines
    assert 'epigram_request_latency_seconds_bucket{route="/chat",le="+Inf"} 2' in lines
    assert 'epigram_request_latency_seconds_count{route="/chat"} 2' in lines
    assert "# TYPE epigram_active_streams gauge" in lines
    assert "epigram_active_streams 0" in lines
    for line in lines:  # every sample line is "name{labels} value" or "name value"
        if not line.startswith("#"):
            name_labels, value = line.rsplit(" ", 1)
            float(value.replace("+Inf", "inf"))
            assert name_labels.startswith("epigram_")


def test_lifecycle_hooks_order(tmp_path):
    root = copy_fixture("services", tmp_path / "svc", MOCK_TOML)
    # The fixture route returns the service objects; return something JSON-serializable instead.
    (root / "app" / "routes" / "index.py").write_text(
        "from app.services.stack import Repo, Session\n\n\n"
        "async def get(repo: Repo, session: Session):\n"
        "    return {\"repo\": type(repo).__name__, \"session\": type(session).__name__}\n"
    )
    app = Epigram(root, profile="test")
    app.asgi()
    events = sys.modules["app.services.events"].EVENTS
    events.clear()

    @app.on_startup
    async def started():
        assert app.registry is not None and app.store is not None
        events.append("user.startup")

    @app.on_shutdown
    async def stopping():
        events.append("user.shutdown")

    assert started.__name__ == "started"  # decorators return the function
    with TestClient(app) as client:
        events.append("serving")
        key = make_key(client, app)
        assert client.get("/", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    assert events == [
        "Db.startup", "Repo.startup", "user.startup", "serving",
        "Session.startup", "Session.shutdown",  # request-scoped service cleaned up after the response
        "user.shutdown", "Repo.shutdown", "Db.shutdown",
    ]
    assert app.store is None and app.registry is None  # resources closed


def test_add_route_escape_hatch(tmp_path):
    app = Epigram(chat_app(tmp_path), profile="test")

    async def get_item(item_id: int, ctx: Context):
        return {"item_id": item_id, "tenant": ctx.tenant.name}

    @chat(model="fast")
    async def custom_chat(req: Chat, ctx: Context) -> stream[str]:
        return ctx.model.stream(req.messages)

    async def bad(x: object):
        return x

    app.add_route("/items/{item_id}", get_item, ["GET"])
    app.add_route("/custom", custom_chat, ["POST"])
    with TestClient(app) as client:
        key = make_key(client, app)
        h = {"Authorization": f"Bearer {key}"}
        assert client.get("/items/7", headers=h).json() == {"item_id": 7, "tenant": "acme"}
        assert client.get("/items/x", headers=h).status_code == 422
        assert client.get("/items/7").status_code == 401
        r = client.post("/custom", json=chat_body(stream=False), headers=h)
        assert r.json()["text"] == "Hello from mock"
    with pytest.raises(StartupError):
        app.add_route("/late", get_item, ["GET"])  # after build

    other = Epigram(chat_app(tmp_path / "b"), profile="test")
    other.add_route("/bad", bad, ["GET"])
    with pytest.raises(StartupError, match="'x'"):
        other.asgi()
    reserved = Epigram(chat_app(tmp_path / "c"), profile="test")
    reserved.add_route("/healthz", get_item, ["GET"])
    with pytest.raises(StartupError, match="reserved"):
        reserved.asgi()


def test_dev_key_created_once(tmp_path, capsys):
    root = chat_app(tmp_path)
    key_file = root / "epigram-data" / "dev-key.txt"

    app = Epigram(root, profile="dev")
    with TestClient(app) as client:
        first = app.dev_key
        assert first is not None and first.startswith("ep_")
        r = client.get("/metrics", headers={"Authorization": f"Bearer {first}"})
        assert r.status_code == 200  # the dev key is an admin key
        keys = client.portal.call(app.store.list_keys)
    out = capsys.readouterr().out
    assert out.count("Dev admin key: ") == 1 and first in out
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert key_file.read_text().strip() == first
    assert [(k.scope, k.prefix) for k in keys] == [("admin", first[:10])]

    again = Epigram(root, profile="dev")
    with TestClient(again) as client:
        assert again.dev_key == first
        assert len(client.portal.call(again.store.list_keys)) == 1
    assert "Dev admin key" not in capsys.readouterr().out


def test_no_dev_key_in_prod(tmp_path, capsys):
    root = chat_app(tmp_path)
    app = Epigram(root, profile="prod")
    with TestClient(app) as client:
        assert app.dev_key is None
        assert client.portal.call(app.store.list_keys) == []
    assert not (root / "epigram-data" / "dev-key.txt").exists()
    assert "Dev admin key" not in capsys.readouterr().out


def _old_segments(events: Path, days: int = 40) -> list[Path]:
    """Write small segments with the real event log, then backdate every closed one (`days=0`: keep them fresh)."""
    from epigram import _core

    events.mkdir(parents=True, exist_ok=True)
    log = _core.EventLog.open(str(events), 256)
    for i in range(40):
        log.append(1, f'{{"n":{i},"pad":"{"x" * 40}"}}')
    log.flush()
    del log
    segs = sorted(events.glob("*.evlog"))
    assert len(segs) >= 3
    old = segs[:-1]
    past = time.time() - days * 86400
    for p in old:
        os.utime(p, (past, past))
    return old


def test_log_retention_deletes_old_segments_at_startup(tmp_path):
    root = chat_app(tmp_path, "\n[storage]\nlog_retention_days = 7\n")
    old = _old_segments(root / "epigram-data" / "events")
    kept = max((root / "epigram-data" / "events").glob("*.evlog"))
    app = Epigram(root, profile="test")
    with TestClient(app) as client:
        client.portal.call(asyncio.sleep, 0.2)  # the retention task runs right after startup
        assert not any(p.exists() for p in old)
        assert kept.exists()  # the active segment is never deleted


def test_log_retention_repeats_on_interval(tmp_path, monkeypatch):
    import epigram.app as app_mod

    monkeypatch.setattr(app_mod, "RETENTION_INTERVAL_S", 0.05)
    root = chat_app(tmp_path, "\n[storage]\nlog_retention_days = 7\n")
    old = _old_segments(root / "epigram-data" / "events", days=0)  # fresh: the startup pass keeps them
    app = Epigram(root, profile="test")
    with TestClient(app) as client:
        client.portal.call(asyncio.sleep, 0.2)
        assert all(p.exists() for p in old)
        past = time.time() - 40 * 86400
        for p in old:
            os.utime(p, (past, past))
        client.portal.call(asyncio.sleep, 0.5)
        assert not any(p.exists() for p in old)
    assert app._retention is None  # cancelled on shutdown
