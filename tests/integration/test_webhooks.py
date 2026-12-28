"""Job webhooks: signing, durable delivery with retries and backoff, restart,
F114 startup checks, no client-supplied URLs, no redirects, no payload or secret in bodies and logs.

Real SQLite and real apps under a test client; deliveries go to a local HTTP receiver on 127.0.0.1 (no external
network). Plain http is allowed only in the dev profile, so end-to-end tests run with ``profile="dev"``."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from _harness import BASE_TOML, write_app
from epigram.app import Epigram
from epigram.errors import StartupError
from epigram.jobs import JobRecord
from epigram.jobs import webhooks as wh
from epigram.runtime.auth import create_key
from epigram.storage.lock import load_purge_hooks
from epigram.storage.sqlite import SqliteStore
from starlette.testclient import TestClient

SECRET = "test-secret-not-real"
SECRET_ENV = "EPIGRAM_TEST_WEBHOOK_SECRET"
SENTINEL = "payload-sentinel-7f3a"

JOBS = '''
from pydantic import BaseModel

from epigram import Job, job


class Note(BaseModel):
    text: str


@job("note")
async def note(job: Job, req: Note) -> None:
    job.progress(1, 1)


@job("boom")
async def boom(job: Job, req: Note) -> None:
    raise RuntimeError("bad input " + req.text)
'''


class Receiver:
    """A local HTTP receiver. ``statuses`` is consumed per request (the last value repeats)."""

    def __init__(self, statuses: list[int] | None = None, location: str | None = None):
        self.statuses = list(statuses or [200])
        self.location = location
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with outer.lock:
                    status = outer.statuses.pop(0) if len(outer.statuses) > 1 else outer.statuses[0]
                    outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": body,
                                           "at": time.monotonic()})
                self.send_response(status)
                if outer.location and 300 <= status < 400:
                    self.send_header("Location", outer.location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str = "/hook/tok-abc123") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.close()


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)


def webhook_toml(url: str, name: str = "ops") -> str:
    return f'\n[webhooks.{name}]\nurl = "{url}"\nsecret_env = "{SECRET_ENV}"\n'


def project(tmp_path: Path, url: str) -> Path:
    return write_app(tmp_path / "proj", BASE_TOML + webhook_toml(url), {"app/jobs/work.py": JOBS})


def key(client: TestClient, app: Epigram, tenant: str = "acme") -> str:
    raw, _ = client.portal.call(create_key, app.store, tenant)
    return raw


def auth(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


def wait_until(pred, timeout: float = 10) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def deliveries(root: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM webhook_deliveries ORDER BY created_at").fetchall()
    finally:
        conn.close()


def capture_logs(caplog, level: int) -> None:
    """Capture epigram and httpx records even when an earlier in-process CLI test raised the epigram logger's level."""
    caplog.set_level(level)
    caplog.set_level(level, logger="epigram")


def recipe_signature(secret: str, header: str, body: bytes) -> bool:
    """The receiver recipe from the module docstring, written independently of epigram."""
    pairs = [p.split("=", 1) for p in header.split(",")]
    t = next(v for k, v in pairs if k == "t")
    sigs = [v for k, v in pairs if k == "v1"]
    if abs(time.time() - int(t)) > 300:
        return False
    expected = hmac.new(secret.encode("utf-8"), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


# -- end to end ---------------------------------------------------------------------------------------------------


def test_signature_matches_docs_recipe(tmp_path, receiver, secret_env, caplog):
    capture_logs(caplog, logging.DEBUG)
    root = project(tmp_path, receiver.url())
    app = Epigram(root, profile="dev")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        res = client.post("/jobs/note?webhook=ops", json={"text": SENTINEL}, headers=auth(raw))
        assert res.status_code == 202, res.text
        job_id = res.json()["job_id"]
        wait_until(lambda: len(receiver.requests) == 1)
        wait_until(lambda: deliveries(root)[0]["state"] == "delivered")
    req = receiver.requests[0]
    header = req["headers"]["Epigram-Signature"]
    assert recipe_signature(SECRET, header, req["body"])
    assert wh.verify(SECRET, header, req["body"])
    assert not wh.verify(SECRET, header, req["body"] + b" ")  # tampered body
    assert not wh.verify("another-test-secret", header, req["body"])
    t = int(header.split(",")[0].removeprefix("t="))
    assert not wh.verify(SECRET, header, req["body"], now=t + 301)  # outside the replay tolerance
    assert req["headers"]["Content-Type"] == "application/json"
    body = json.loads(req["body"])
    assert body["type"] == "job.finished" and len(body["delivery_id"]) == 32
    assert set(body["job"]) == {"id", "name", "state", "attempt", "created_at", "finished_at"}
    assert body["job"]["id"] == job_id and body["job"]["name"] == "note" and body["job"]["state"] == "succeeded"
    assert body["delivery_id"] == deliveries(root)[0]["id"]
    assert SENTINEL.encode() not in req["body"]  # never the job's input
    logs = caplog.text
    assert f"webhook ops: job {job_id} delivered (attempt 1)" in logs  # (so the checks below are not vacuous)
    for leaked in (SECRET, SENTINEL, "tok-abc123"):
        assert leaked not in logs


def test_verify_rejects_malformed_headers_without_raising():
    body, t = b'{"a": 1}', 1_700_000_000
    good = wh.sign(SECRET, t, body)
    assert wh.verify(SECRET, good, body, now=t)
    v1 = good.split("v1=")[1]
    for header in (f"t={t},v1=\u00e9{v1[1:]}", f"t={t},v1=\u2603", f"t={'9' * 400},v1={v1}", f"t={t},v1=",
                   "t=,v1=00", "garbage", "", None, 12345, b"t=1,v1=00"):
        assert wh.verify(SECRET, header, body, now=t) is False, header
    assert wh.verify(SECRET, f"t={t},v1=\u00e9,v1={v1}", body, now=t)  # one good candidate still passes
    assert wh.verify(SECRET, good, "not bytes", now=t) is False  # type: ignore[arg-type]


def test_failed_job_notifies_without_error_text(tmp_path, receiver, secret_env, caplog):
    capture_logs(caplog, logging.DEBUG)
    root = project(tmp_path, receiver.url())
    app = Epigram(root, profile="dev")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        failed = client.post("/jobs/boom?webhook=ops", json={"text": SENTINEL}, headers=auth(raw)).json()["job_id"]
        wait_until(lambda: len(receiver.requests) == 1)
    body = json.loads(receiver.requests[0]["body"])
    assert body["job"] == {**body["job"], "id": failed, "state": "failed"}
    assert SENTINEL.encode() not in receiver.requests[0]["body"] and b"bad input" not in receiver.requests[0]["body"]
    assert SENTINEL not in caplog.text and SECRET not in caplog.text


def test_no_client_supplied_url(tmp_path, receiver, secret_env):
    root = project(tmp_path, receiver.url())
    app = Epigram(root, profile="dev")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        for bad in (receiver.url("/evil"), "https://evil.invalid/x", "OPS"):
            res = client.post(f"/jobs/note?webhook={bad}", json={"text": "x"}, headers=auth(raw))
            assert res.status_code == 422 and res.json()["error"]["code"] == "invalid_request"
        # A record naming something other than a configured webhook (never possible through the API) is not sent.
        record = JobRecord(id="a" * 32, tenant_id="t", key_id="k", name="note", state="succeeded", attempt=1,
                           payload=b"{}", webhook=receiver.url("/evil"))
        client.portal.call(app.jobs.listener.job_finished, record)
        time.sleep(0.3)
    assert receiver.requests == [] and deliveries(root) == []


def test_missed_delivery_recovered_at_startup(tmp_path, receiver, secret_env):
    root = project(tmp_path, receiver.url())
    app = Epigram(root, profile="dev")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        job_id = client.post("/jobs/note?webhook=ops", json={"text": "x"}, headers=auth(raw)).json()["job_id"]
        wait_until(lambda: len(receiver.requests) == 1)
        wait_until(lambda: deliveries(root) and deliveries(root)[0]["state"] == "delivered")
    # The process died between finishing the job and writing the delivery row.
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    conn.execute("DELETE FROM webhook_deliveries")
    conn.commit()
    conn.close()
    again = Epigram(root, profile="dev")
    with TestClient(again.asgi()):
        wait_until(lambda: len(receiver.requests) == 2)
    assert json.loads(receiver.requests[1]["body"])["job"]["id"] == job_id


# -- startup checks (F114) ----------------------------------------------------------------------------------------


def _startup_error(root: Path, profile: str) -> StartupError:
    app = Epigram(root, profile=profile)
    with pytest.raises(StartupError) as info, TestClient(app.asgi()):
        pass
    return info.value


def test_f114_missing_secret_refuses_startup(tmp_path, monkeypatch):
    monkeypatch.delenv(SECRET_ENV, raising=False)
    root = project(tmp_path, "https://hooks.invalid/epigram")
    err = _startup_error(root, "test")
    assert err.diagnostic is not None and err.diagnostic.code == "F114" and err.diagnostic.severity == "error"
    assert SECRET_ENV in str(err)


@pytest.mark.parametrize(
    ("url", "profile", "needle"),
    [
        ("http://hooks.invalid/epigram", "test", "plain http"),
        ("https://user:pw@hooks.invalid/epigram", "test", "credentials"),
        ("ftp://hooks.invalid/epigram", "dev", "absolute https"),
        ("/relative/path", "dev", "absolute https"),
    ],
)
def test_f114_bad_url_refuses_startup(tmp_path, secret_env, url, profile, needle):
    root = project(tmp_path, url)
    err = _startup_error(root, profile)
    assert err.diagnostic is not None and err.diagnostic.code == "F114"
    assert needle in str(err)
    assert "pw" not in str(err).replace("http", "")


def test_https_url_accepted_outside_dev(tmp_path, secret_env):
    root = project(tmp_path, "https://hooks.invalid/epigram")
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()):
        assert isinstance(app.jobs.listener, wh.WebhookDispatcher)


# -- dispatcher: retries, backoff, restart, redirects -------------------------------------------------------------


async def _seed(db: SqliteStore, job_id: str = "j" * 32) -> JobRecord:
    tenant = await db.ensure_tenant("acme")
    return JobRecord(id=job_id, tenant_id=tenant.id, key_id="k", name="note", state="succeeded", attempt=1,
                     payload=SENTINEL.encode(), webhook="ops", created_at="2026-12-22T00:00:00+00:00",
                     finished_at="2026-12-22T00:00:01+00:00")


def _dispatcher(db: SqliteStore, url: str, **kw) -> wh.WebhookDispatcher:
    endpoint = wh.Endpoint(name="ops", url=url, secret=SECRET.encode())
    return wh.WebhookDispatcher({"ops": endpoint}, db, **kw)


async def _rows(db: SqliteStore) -> list[dict]:
    return await db.run(lambda c: [dict(r) for r in c.execute("SELECT * FROM webhook_deliveries").fetchall()])


async def _until(pred, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


def test_retry_backoff(tmp_path):
    receiver = Receiver([500, 503, 200])

    async def main() -> None:
        db = SqliteStore(tmp_path / "metadata.db")
        d = _dispatcher(db, receiver.url(), backoff_s=0.2)
        await d.start()
        try:
            await d.job_finished(await _seed(db))
            await d.job_finished(await _seed(db))  # a repeated notification is a no-op

            async def delivered() -> bool:
                rows = await _rows(db)
                return bool(rows) and rows[0]["state"] == "delivered"

            await _until(delivered)
            rows = await _rows(db)
            assert len(rows) == 1 and rows[0]["attempts"] == 3 and rows[0]["finished_at"]
        finally:
            await d.stop(5)
            await db.close()

    try:
        asyncio.run(main())
    finally:
        receiver.close()
    times = [r["at"] for r in receiver.requests]
    assert len(times) == 3
    gap1, gap2 = times[1] - times[0], times[2] - times[1]
    assert gap1 >= 0.2 * 0.9 and gap2 >= 0.4 * 0.9 and gap2 > gap1  # exponential: 0.2 s, then 0.4 s
    bodies = {r["body"] for r in receiver.requests}
    assert len(bodies) == 1  # the same body (and delivery_id) on every attempt
    stamps = [r["headers"]["Epigram-Signature"] for r in receiver.requests]
    assert all(wh.verify(SECRET, s, receiver.requests[0]["body"]) for s in stamps)


def test_gives_up_after_max_retries(tmp_path, caplog):
    capture_logs(caplog, logging.INFO)
    receiver = Receiver([500])

    async def main() -> None:
        db = SqliteStore(tmp_path / "metadata.db")
        d = _dispatcher(db, receiver.url(), backoff_s=0.01)
        assert d.max_retries == wh.MAX_RETRIES == 5
        await d.start()
        try:
            await d.job_finished(await _seed(db))

            async def failed() -> bool:
                rows = await _rows(db)
                return bool(rows) and rows[0]["state"] == "failed"

            await _until(failed)
            row = (await _rows(db))[0]
            assert row["attempts"] == 6 and row["last_error"] == "HTTP 500"
        finally:
            await d.stop(5)
            await db.close()

    try:
        asyncio.run(main())
    finally:
        receiver.close()
    assert len(receiver.requests) == 6  # first attempt + 5 retries
    assert "giving up" in caplog.text and "tok-abc123" not in caplog.text and SECRET not in caplog.text


def test_delivery_survives_restart(tmp_path):
    receiver = Receiver([500, 200])
    path = tmp_path / "metadata.db"

    async def first() -> str:
        db = SqliteStore(path)
        d = _dispatcher(db, receiver.url(), backoff_s=30.0)  # the retry is far in the future
        await d.start()
        try:
            await d.job_finished(await _seed(db))

            async def tried() -> bool:
                rows = await _rows(db)
                return bool(rows) and rows[0]["attempts"] == 1

            await _until(tried)
            return (await _rows(db))[0]["id"]
        finally:
            await d.stop(5)
            await db.close()

    async def second() -> dict:
        conn = sqlite3.connect(path)  # make the retry due now (as if the backoff had passed while stopped)
        conn.execute("UPDATE webhook_deliveries SET next_attempt = 0")
        conn.commit()
        conn.close()
        db = SqliteStore(path)
        d = _dispatcher(db, receiver.url(), backoff_s=30.0)
        await d.start()
        try:

            async def delivered() -> bool:
                return (await _rows(db))[0]["state"] == "delivered"

            await _until(delivered)
            return (await _rows(db))[0]
        finally:
            await d.stop(5)
            await db.close()

    try:
        delivery_id = asyncio.run(first())
        assert len(receiver.requests) == 1
        row = asyncio.run(second())
    finally:
        receiver.close()
    assert row["id"] == delivery_id and row["attempts"] == 2
    assert len(receiver.requests) == 2
    assert json.loads(receiver.requests[1]["body"])["delivery_id"] == delivery_id


def test_redirect_not_followed(tmp_path):
    target = Receiver([200])
    bouncer = Receiver([302], location=target.url("/internal"))

    async def main() -> dict:
        db = SqliteStore(tmp_path / "metadata.db")
        d = _dispatcher(db, bouncer.url(), backoff_s=30.0)
        await d.start()
        try:
            await d.job_finished(await _seed(db))

            async def tried() -> bool:
                rows = await _rows(db)
                return bool(rows) and rows[0]["attempts"] == 1

            await _until(tried)
            return (await _rows(db))[0]
        finally:
            await d.stop(5)
            await db.close()

    try:
        row = asyncio.run(main())
    finally:
        bouncer.close()
        target.close()
    assert len(bouncer.requests) == 1 and target.requests == []
    assert row["state"] == "pending" and "redirects are not followed" in row["last_error"]


def test_connection_error_retried(tmp_path):
    receiver = Receiver()
    url = receiver.url()
    receiver.close()  # nothing listens on the port any more

    async def main() -> dict:
        db = SqliteStore(tmp_path / "metadata.db")
        d = _dispatcher(db, url, backoff_s=30.0, timeout_s=2.0)
        await d.start()
        try:
            await d.job_finished(await _seed(db))

            async def tried() -> bool:
                rows = await _rows(db)
                return bool(rows) and rows[0]["attempts"] == 1

            await _until(tried)
            return (await _rows(db))[0]
        finally:
            await d.stop(5)
            await db.close()

    row = asyncio.run(main())
    assert row["state"] == "pending" and row["last_error"] == "ConnectError" and row["next_attempt"] > time.time()


def test_purge_hook_deletes_deliveries(tmp_path, receiver, secret_env):
    root = project(tmp_path, receiver.url())
    app = Epigram(root, profile="dev")
    with TestClient(app.asgi()) as client:
        a, b = key(client, app, "acme"), key(client, app, "globex")
        client.post("/jobs/note?webhook=ops", json={"text": "x"}, headers=auth(a))
        client.post("/jobs/note?webhook=ops", json={"text": "x"}, headers=auth(b))
        wait_until(lambda: len(receiver.requests) == 2)
        wait_until(lambda: len(deliveries(root)) == 2)
        tenant = client.portal.call(app.store.ensure_tenant, "acme")
    hook = load_purge_hooks()["webhook_deliveries"]
    data = root / "epigram-data"
    assert asyncio.run(hook(data, tenant.id, dry_run=True)) == 1
    assert asyncio.run(hook(data, tenant.id, dry_run=False)) == 1
    rows = deliveries(root)
    assert len(rows) == 1 and rows[0]["tenant_id"] != tenant.id
