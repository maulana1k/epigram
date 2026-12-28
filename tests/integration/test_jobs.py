"""Jobs: `@job`, the SQLite job store with leases, the runner with drain and
checkpoints, the `/jobs` endpoints and `app/jobs/` discovery (F206). Real SQLite and real apps under a test client;
the SIGKILL resume test (real `epigram run`) is in test_m6_exit.py."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import time
import types
from datetime import date
from pathlib import Path

import pytest
from _harness import BASE_TOML, write_app
from epigram.app import Epigram
from epigram.errors import StartupError
from epigram.jobs import CHUNK_OFFSET_KEY, job
from epigram.runtime.auth import create_key
from epigram.storage.lock import load_purge_hooks
from starlette.testclient import TestClient

JOBS = '''
import asyncio
from pathlib import Path

from pydantic import BaseModel

from epigram import Job, Message, job

RAN = Path(__file__).resolve().parents[2] / "ran.txt"


class Items(BaseModel):
    items: list[int]
    delay: float = 0.0


def mark(text: str) -> None:
    with RAN.open("a", encoding="utf-8") as f:
        f.write(text + "\\n")


@job("count", concurrency=2)
async def count(job: Job, req: Items) -> None:
    async for chunk in job.chunks(req.items, size=2):
        mark(",".join(str(i) for i in chunk))
        if req.delay:
            await asyncio.sleep(req.delay)


@job("flaky", retries=2)
async def flaky(job: Job, req: Items) -> None:
    mark(f"attempt {job.attempt}")
    raise RuntimeError("could not reach someone@example.com")


@job("usage")
async def usage(job, req: Items) -> None:
    await job.ctx.models["fast"].complete([Message(role="user", content="hello")])
    await job.save({"step": "done"})
    job.progress(1, 1)
'''


def ran(root: Path) -> list[str]:
    path = root / "ran.txt"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return write_app(tmp_path / "proj", BASE_TOML, {"app/jobs/work.py": JOBS})


def key(client: TestClient, app: Epigram, tenant: str = "acme") -> str:
    raw, _ = client.portal.call(create_key, app.store, tenant)
    return raw


def auth(raw: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}", **extra}


def wait_state(client: TestClient, raw: str, job_id: str, states: set[str], timeout: float = 10) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/jobs/{job_id}", headers=auth(raw)).json()
        if body.get("state") in states:
            return body
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} never reached {states}: {body}")


def wait_until(pred, timeout: float = 10) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def db_row(root: Path, job_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        conn.close()


# -- endpoints ----------------------------------------------------------------------------------------------------


def test_submit_returns_202(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        res = client.post("/jobs/count", json={"items": [1, 2, 3, 4, 5]}, headers=auth(raw))
        assert res.status_code == 202, res.text
        body = res.json()
        assert body["state"] == "queued" and len(body["job_id"]) == 32
        assert res.headers["x-request-id"]
        done = wait_state(client, raw, body["job_id"], {"succeeded"})
        assert done["progress"] == {"done": 5, "total": 5}
        assert done["attempt"] == 1 and done["error"] is None and done["finished_at"]
        assert "payload" not in done and "checkpoint" not in done
    assert ran(root) == ["1,2", "3,4", "5"]


def test_auth_scope_and_tenant_isolation(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        assert client.post("/jobs/count", json={"items": []}).status_code == 401
        raw, other = key(client, app), key(client, app, "globex")
        job_id = client.post("/jobs/count", json={"items": [1]}, headers=auth(raw)).json()["job_id"]
        res = client.get(f"/jobs/{job_id}", headers=auth(other))
        assert res.status_code == 404 and res.json()["error"]["code"] == "not_found"
        assert client.post(f"/jobs/{job_id}/cancel", headers=auth(other)).status_code == 404
        assert client.post("/jobs/nope", json={}, headers=auth(raw)).json()["error"]["code"] == "not_found"


def test_invalid_payload_422_never_echoes_input(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        res = client.post("/jobs/count", json={"items": ["secret-value-xyz"]}, headers=auth(raw))
        assert res.status_code == 422 and res.json()["error"]["code"] == "invalid_request"
        assert "secret-value-xyz" not in res.text


def test_idempotent_resubmit_same_job(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        h = auth(raw, **{"Idempotency-Key": "import-1"})
        first = client.post("/jobs/count", json={"items": [1, 2]}, headers=h)
        second = client.post("/jobs/count", json={"items": [1, 2]}, headers=h)
        assert first.status_code == second.status_code == 202
        assert first.json()["job_id"] == second.json()["job_id"]
        # The same key on another tenant is another job.
        raw_other = key(client, app, "globex")
        other = client.post("/jobs/count", json={"items": [1, 2]}, headers=auth(raw_other, **{"Idempotency-Key": "import-1"}))
        assert other.json()["job_id"] != first.json()["job_id"]
        wait_state(client, raw, first.json()["job_id"], {"succeeded"})
        wait_state(client, raw_other, other.json()["job_id"], {"succeeded"})
    assert ran(root).count("1,2") == 2  # once per tenant


def test_idempotency_conflict_409(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        h = auth(raw, **{"Idempotency-Key": "import-2"})
        assert client.post("/jobs/count", json={"items": [1]}, headers=h).status_code == 202
        res = client.post("/jobs/count", json={"items": [2]}, headers=h)
        assert res.status_code == 409 and res.json()["error"]["code"] == "idempotency_conflict"


def test_retries_then_failed(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        app.job_store.retry_backoff_s = 0.01
        raw = key(client, app)
        job_id = client.post("/jobs/flaky", json={"items": []}, headers=auth(raw)).json()["job_id"]
        body = wait_state(client, raw, job_id, {"failed"})
        assert body["attempt"] == 3  # 1 run + 2 retries
        assert body["error"].startswith("RuntimeError: could not reach ")
        assert "someone@example.com" not in body["error"]  # [storage] log_prompts = "redacted" (default)
    assert ran(root) == ["attempt 1", "attempt 2", "attempt 3"]


def test_cancel(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        job_id = client.post("/jobs/count", json={"items": list(range(20)), "delay": 0.2}, headers=auth(raw)).json()["job_id"]
        wait_until(lambda: len(ran(root)) >= 1)
        res = client.post(f"/jobs/{job_id}/cancel", headers=auth(raw))
        assert res.status_code == 200 and res.json()["state"] == "cancelled"
        client.portal.call(asyncio.sleep, 0.5)
        assert wait_state(client, raw, job_id, {"cancelled"})["finished_at"]
        assert app.jobs.active == 0
        # A finished job is returned unchanged.
        assert client.post(f"/jobs/{job_id}/cancel", headers=auth(raw)).json()["state"] == "cancelled"
    assert len(ran(root)) < 10


def test_revoked_key_cancels(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw, record = client.portal.call(create_key, app.store, "acme")
        admin = key(client, app)  # same tenant, reads the status after the submitting key is revoked
        job_id = client.post("/jobs/count", json={"items": list(range(20)), "delay": 0.2}, headers=auth(raw)).json()["job_id"]
        wait_until(lambda: len(ran(root)) >= 1)
        client.portal.call(app.store.revoke_key, record.id)
        body = wait_state(client, admin, job_id, {"cancelled"})
        assert "revoked" in body["error"]
    assert len(ran(root)) < 10


def test_job_ctx_metered_against_submitting_key(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        job_id = client.post("/jobs/usage", json={"items": []}, headers=auth(raw)).json()["job_id"]
        assert wait_state(client, raw, job_id, {"succeeded"})["progress"] == {"done": 1, "total": 1}
        rows = client.portal.call(app.store.usage, date(2000, 1, 1), "route")
        assert [r["route"] for r in rows] == ["/jobs/usage"]
        assert rows[0]["requests"] == 1 and rows[0]["cost_usd"] > 0
    assert json.loads(db_row(root, job_id)["checkpoint"]) == {"step": "done"}


def test_reserved_jobs_path(tmp_path):
    for rel in ("app/routes/jobs.py", "app/routes/jobs/run.py"):
        root = write_app(tmp_path / rel.replace("/", "_"), BASE_TOML, {rel: "async def get() -> dict:\n    return {}\n"})
        with pytest.raises(StartupError, match="reserved"):
            Epigram(root, profile="test").asgi()


# -- drain, restart and resume ------------------------------------------------------------------------------------


def test_drain_releases_lease(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        job_id = client.post("/jobs/count", json={"items": list(range(10)), "delay": 0.3}, headers=auth(raw)).json()["job_id"]
        wait_until(lambda: len(ran(root)) >= 2)
    # Shutdown drained: the current chunk finished and was checkpointed, then the lease was released.
    row = db_row(root, job_id)
    assert row["state"] == "queued" and row["lease_owner"] is None and row["lease_expires"] is None
    assert row["attempt"] == 0  # a drained run does not count as an attempt
    offset = json.loads(row["checkpoint"])[CHUNK_OFFSET_KEY]
    assert offset == 2 * len(ran(root)) and row["done"] == offset
    before = ran(root)
    again = Epigram(root, profile="test")
    with TestClient(again.asgi()) as client:
        raw = key(client, again)
        client.portal.call(again.job_store.db.run, lambda c: None)
        wait_until(lambda: db_row(root, job_id)["state"] == "succeeded", timeout=15)
    after = ran(root)[len(before):]
    assert after[0] == f"{offset},{offset + 1}"  # resumed at the checkpoint, no finished chunk ran again
    assert before + after == ["0,1", "2,3", "4,5", "6,7", "8,9"]


def test_abandoned_running_job_released_at_startup(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        job_id = client.post("/jobs/count", json={"items": [1, 2]}, headers=auth(raw)).json()["job_id"]
        wait_state(client, raw, job_id, {"succeeded"})
    # Simulate a process killed mid-run: the row says running with a long lease.
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    conn.execute("UPDATE jobs SET state='running', finished_at=NULL, lease_owner='dead', lease_expires=?, "
                 "checkpoint=?, attempt=1 WHERE id=?", (time.time() + 3600, json.dumps({CHUNK_OFFSET_KEY: 0}), job_id))
    conn.commit()
    conn.close()
    again = Epigram(root, profile="test")
    with TestClient(again.asgi()):
        wait_until(lambda: db_row(root, job_id)["state"] == "succeeded")
    assert db_row(root, job_id)["attempt"] == 1


def _simulate_crash(root: Path, job_id: str) -> None:
    """Leave the row as a killed process does: running, with a long lease."""
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    conn.execute("UPDATE jobs SET state='running', finished_at=NULL, error=NULL, lease_owner='dead', lease_expires=?, "
                 "checkpoint=?, attempt=1 WHERE id=?", (time.time() + 3600, json.dumps({CHUNK_OFFSET_KEY: 0}), job_id))
    conn.commit()
    conn.close()


def test_crash_loop_capped(root):
    """A job that keeps killing the process is failed after retries + 1 crash recoveries (``count`` has retries=0:
    one crash resumes, the second recovery fails it) instead of being retried forever."""
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        job_id = client.post("/jobs/count", json={"items": [1, 2]}, headers=auth(raw)).json()["job_id"]
        wait_state(client, raw, job_id, {"succeeded"})
    assert db_row(root, job_id)["recoveries"] == 0
    _simulate_crash(root, job_id)
    with TestClient(Epigram(root, profile="test").asgi()):
        wait_until(lambda: db_row(root, job_id)["state"] == "succeeded")
    assert db_row(root, job_id)["recoveries"] == 1  # first crash: resumed
    _simulate_crash(root, job_id)
    before = len(ran(root))
    with TestClient(Epigram(root, profile="test").asgi()):
        wait_until(lambda: db_row(root, job_id)["state"] == "failed")
    row = db_row(root, job_id)
    assert row["recoveries"] == 2 and "server process died 2 times" in row["error"]
    assert len(ran(root)) == before  # not run again


# -- webhook hook contract ----------------------------------------------------------------------------------


def test_finish_listener_hook(tmp_path, monkeypatch):
    root = write_app(
        tmp_path / "proj",
        BASE_TOML + '\n[webhooks.ops]\nurl = "https://hooks.invalid/epigram"\nsecret_env = "OPS_TEST_SECRET"\n',
        {"app/jobs/work.py": JOBS},
    )
    monkeypatch.setenv("OPS_TEST_SECRET", "test-only-not-a-secret")
    events: list = []

    class Listener:
        async def start(self):
            events.append("start")

        async def job_finished(self, record):
            events.append((record.id, record.state, record.webhook))

        async def stop(self, timeout_s):
            events.append("stop")

    module = types.ModuleType("epigram.jobs.webhooks")
    module.create_listener = lambda config, db: Listener()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "epigram.jobs.webhooks", module)
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        bad = client.post("/jobs/count?webhook=https://evil.invalid/x", json={"items": [1]}, headers=auth(raw))
        assert bad.status_code == 422  # only configured names, never a URL
        a = client.post("/jobs/count?webhook=ops", json={"items": [1]}, headers=auth(raw)).json()["job_id"]
        b = client.post("/jobs/count", json={"items": [1]}, headers=auth(raw)).json()["job_id"]  # no webhook
        assert wait_state(client, raw, a, {"succeeded"})["webhook"] == "ops"
        wait_state(client, raw, b, {"succeeded"})
        wait_until(lambda: (a, "succeeded", "ops") in events)
    assert events[0] == "start" and events[-1] == "stop"
    assert [e for e in events if isinstance(e, tuple)] == [(a, "succeeded", "ops")]


# -- discovery (F206) ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "needle"),
    [
        ("from epigram import job\n\n@job('x')\ndef run(job, p: int):\n    pass\n", "async def"),
        ("from epigram import job\n\n@job('x')\nasync def run(job):\n    pass\n", "exactly two"),
        ("from epigram import job\n\n@job('x')\nasync def run(job, p):\n    pass\n", "annotation"),
        ("from epigram import job\n\n@job('x')\nasync def run(job: int, p: int):\n    pass\n", "must be the Job"),
        ("import nonexistent_module_xyz\n", "import failed"),
        ("from epigram import job\n\n@job('bad name!')\nasync def run(job, p: int):\n    pass\n", "import failed"),
    ],
)
def test_f206_bad_job_file(tmp_path, source, needle):
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/jobs/bad.py": source})
    with pytest.raises(StartupError, match=needle) as info:
        Epigram(root, profile="test").asgi()
    assert info.value.diagnostic.code == "F206"
    assert info.value.diagnostic.file == "app/jobs/bad.py"


def test_f206_duplicate_job_name(tmp_path):
    src = "from epigram import job\n\n@job('same')\nasync def run(job, p: int):\n    pass\n"
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/jobs/a.py": src, "app/jobs/b.py": src})
    with pytest.raises(StartupError, match="duplicate job name 'same'") as info:
        Epigram(root, profile="test").asgi()
    assert info.value.diagnostic.code == "F206"


def test_job_decorator_validates_options():
    with pytest.raises(ValueError, match="concurrency"):
        job("x", concurrency=0)
    with pytest.raises(ValueError, match="retries"):
        job("x", retries=-1)


# -- purge --------------------------------------------------------------------------------------------------------


def test_purge_hook_deletes(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        a, b = key(client, app, "acme"), key(client, app, "globex")
        ja = client.post("/jobs/count", json={"items": [1]}, headers=auth(a)).json()["job_id"]
        jb = client.post("/jobs/count", json={"items": [1]}, headers=auth(b)).json()["job_id"]
        wait_state(client, a, ja, {"succeeded"})
        tenant = client.portal.call(app.store.ensure_tenant, "acme")
    hook = load_purge_hooks()["jobs"]
    data = root / "epigram-data"
    assert asyncio.run(hook(data, tenant.id, dry_run=True)) == 1
    assert db_row(root, ja) is not None
    assert asyncio.run(hook(data, tenant.id, dry_run=False)) == 1
    assert db_row(root, ja) is None and db_row(root, jb) is not None


# The SIGKILL resume test (real `epigram run`) lives in test_m6_exit.py.
