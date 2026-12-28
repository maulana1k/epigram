"""Feedback against real SQLite and real event-log segments.

Requests go through the real app (mock model) so the event log holds real records; feedback is posted to
`POST /feedback/{request_id}` with real API keys. `epigram export feedback` and `epigram purge` run as subprocesses, as a
user runs them. Every value here is synthetic (example.com addresses, made-up numbers).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, write_app
from epigram import pii
from epigram.app import Epigram
from epigram.cli.cmd_export import export_rows
from epigram.config import load_config
from epigram.errors import StartupError
from epigram.runtime.auth import create_key
from starlette.testclient import TestClient

EPIGRAM = str(Path(sys.executable).parent / "epigram")
SYNTHETIC_EMAIL = "feedback.tester@example.com"
CORRECTION = f"The answer should mention the refund policy; reach me at {SYNTHETIC_EMAIL}"

CONTEXT_ROUTE = """
from epigram import Chat, Context, chat


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> str:
    return ctx.feedback_url
"""


def epigram(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=dict(os.environ), capture_output=True, text=True,
                          timeout=120)


def make_root(tmp_path: Path, toml_extra: str = "") -> Path:
    return write_app(tmp_path / "proj", BASE_TOML + toml_extra, {"app/routes/chat.py": CHAT_ROUTE})


def auth(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


def key(client: TestClient, app: Epigram, tenant: str) -> str:
    raw, _ = client.portal.call(create_key, app.store, tenant)
    return raw


def ask(client: TestClient, raw: str, text: str = "hello") -> str:
    res = client.post("/chat", json=chat_body(text), headers=auth(raw))
    assert res.status_code == 200, res.text
    return res.headers["x-request-id"]


def rows(root: Path) -> list[dict]:
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM feedback ORDER BY tenant_id, request_id")]
    finally:
        conn.close()


def tenant_of(root: Path, name: str) -> str:
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    try:
        return conn.execute("SELECT id FROM tenants WHERE name = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def test_post_202_and_upsert(tmp_path):
    root = make_root(tmp_path)
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app, "acme")
        rid = ask(client, raw)
        res = client.post(f"/feedback/{rid}", json={"score": 1, "label": "helpful"}, headers=auth(raw))
        assert res.status_code == 202, res.text
        assert res.json() == {"request_id": rid}
        assert res.headers["x-request-id"]
        first = rows(root)
        assert [(r["request_id"], r["score"], r["label"], r["correction"]) for r in first] == [
            (rid, 1, "helpful", None)
        ]
        # A repeat post replaces the row (last wins) and keeps created_at.
        res = client.post(f"/feedback/{rid}", json={"score": -1, "correction": "shorter please"}, headers=auth(raw))
        assert res.status_code == 202
        [row] = rows(root)
        assert (row["score"], row["label"], row["correction"]) == (-1, None, "shorter please")
        assert row["created_at"] == first[0]["created_at"]
        assert row["updated_at"] >= row["created_at"]
        assert row["tenant_id"] == tenant_of(root, "acme")
        # The request is not looked up: an id the event log never saw is accepted (export reports it, F905).
        assert client.post("/feedback/unknown-request-1", json={"score": 0}, headers=auth(raw)).status_code == 202
        assert len(rows(root)) == 2


def test_feedback_url_matches_endpoint(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/routes/ctx.py": CONTEXT_ROUTE})
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app, "acme")
        res = client.post("/ctx", json=chat_body("hi"), headers=auth(raw))
        assert res.status_code == 200, res.text
        url = f"/feedback/{res.headers['x-request-id']}"
        assert url in res.text  # the handler's answer is ctx.feedback_url
        assert client.post(url, json={"score": 1}, headers=auth(raw)).status_code == 202


@pytest.mark.parametrize(
    "body",
    [
        {"score": 2},
        {"score": -2},
        {"score": "1"},
        {"score": True},
        {"score": 0.5},
        {},
        {"score": 1, "label": "x" * 65},
        {"score": 1, "correction": "y" * (8 * 1024 + 1)},
        {"score": 1, "unknown": "field"},
    ],
)
def test_bad_score_422(tmp_path, body):
    root = make_root(tmp_path)
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app, "acme")
        res = client.post("/feedback/req-1", json=body, headers=auth(raw))
        assert res.status_code == 422, res.text
        assert res.json()["error"]["code"] == "invalid_request"
        assert "y" * 50 not in res.text and "x" * 65 not in res.text  # the body is never echoed
        # Bounds are inclusive: 64 characters of label, 8 KiB of correction.
        ok = {"score": 1, "label": "x" * 64, "correction": "y" * (8 * 1024)}
        assert client.post("/feedback/req-1", json=ok, headers=auth(raw)).status_code == 202
        res = client.post("/feedback/req-1", content=b"not json", headers=auth(raw))
        assert res.status_code == 422
    assert [r["score"] for r in rows(root)] == [1]


def test_requires_key(tmp_path):
    root = make_root(tmp_path)
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        res = client.post("/feedback/req-1", json={"score": 1})
        assert res.status_code == 401
        res = client.post("/feedback/req-1", json={"score": 1}, headers=auth("ep_not_a_real_key"))
        assert res.status_code == 401
        assert client.get("/feedback/req-1").status_code == 405
    assert rows(root) == []


def test_correction_redacted(tmp_path):
    root = make_root(tmp_path)
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app, "acme")
        label = f"wrong {SYNTHETIC_EMAIL}"
        res = client.post("/feedback/req-1", json={"score": -1, "label": label, "correction": CORRECTION},
                          headers=auth(raw))
        assert res.status_code == 202
    [row] = rows(root)
    assert SYNTHETIC_EMAIL not in row["correction"] and SYNTHETIC_EMAIL not in row["label"]
    assert row["correction"] == pii.redact(CORRECTION)[0]
    assert row["label"] == pii.redact(label)[0]
    db = (root / "epigram-data" / "metadata.db").read_bytes()
    assert SYNTHETIC_EMAIL.encode() not in db


@pytest.mark.parametrize(("mode", "stored"), [("full", CORRECTION), ("off", None)])
def test_correction_follows_log_prompts(tmp_path, mode, stored):
    root = make_root(tmp_path, f'\n[storage]\nlog_prompts = "{mode}"\n')
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app, "acme")
        client.post("/feedback/req-1", json={"score": 0, "correction": CORRECTION}, headers=auth(raw))
    assert rows(root)[0]["correction"] == stored


def _two_tenants(root: Path) -> tuple[str, str, str]:
    """acme asks twice and rates its first answer; globex posts feedback on acme's second request id."""
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        acme, globex = key(client, app, "acme"), key(client, app, "globex")
        rid1, rid2 = ask(client, acme, "first question"), ask(client, acme, "second question")
        assert client.post(f"/feedback/{rid1}", json={"score": 1, "correction": CORRECTION},
                           headers=auth(acme)).status_code == 202
        assert client.post(f"/feedback/{rid2}", json={"score": -1, "label": "spam"},
                           headers=auth(globex)).status_code == 202
    return rid1, rid2, tenant_of(root, "acme")


def test_other_tenant_row_never_joined(tmp_path):
    root = make_root(tmp_path)
    rid1, rid2, acme_id = _two_tenants(root)
    config = load_config(root, "test")
    exported, missing = export_rows(config, None, None)
    # globex's row names acme's request id, but only globex's records are searched: never joined, reported F905.
    assert missing == 1
    assert [(r["tenant_id"], r["request_id"]) for r in exported] == [(acme_id, rid1)]
    assert all(r["request_id"] != rid2 for r in exported)


def test_export_jsonl(tmp_path):
    root = make_root(tmp_path)
    rid1, _rid2, acme_id = _two_tenants(root)
    res = epigram("export", "feedback", "--format", "jsonl", cwd=root)
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["request_id"] == rid1 and row["tenant_id"] == acme_id
    assert row["score"] == 1 and row["route"] == "/chat" and row["model"] == "fast"
    assert row["canary"] is False and row["prompt"] is None
    assert SYNTHETIC_EMAIL not in res.stdout  # correction stored redacted
    assert row["input"] == [{"role": "user", "content": "first question"}]
    assert row["output"]
    assert "F905" in res.stderr

    res = epigram("export", "feedback", "--json", cwd=root)
    obj = json.loads(res.stdout)
    assert obj["ok"] is True and obj["data"]["exported"] == 1 and obj["data"]["missing"] == 1
    assert obj["data"]["untrusted_notice"]
    assert [d["code"] for d in obj["diagnostics"]] == ["F905"]

    res = epigram("export", "feedback", "--route", "/other", "--json", cwd=root)
    assert json.loads(res.stdout)["data"]["exported"] == 0

    res = epigram("feedback", "stats", "--json", cwd=root)
    data = json.loads(res.stdout)["data"]
    assert data == {"since": None, "rows": 2, "by_score": {"-1": 1, "0": 0, "1": 1}, "mean_score": 0.0,
                    "with_correction": 1}
    human = epigram("feedback", "stats", cwd=root)
    assert human.returncode == 0 and "2 row(s)" in human.stdout
    for out in (res.stdout, human.stdout):  # counts and scores only, never feedback text
        assert "refund" not in out and "spam" not in out


def test_purge_deletes_feedback(tmp_path):
    root = make_root(tmp_path)
    _two_tenants(root)
    res = epigram("purge", "--tenant", "acme", "--dry-run", "--json", cwd=root)
    assert json.loads(res.stdout)["data"]["deleted"]["feedback"] == 1
    assert len(rows(root)) == 2
    res = epigram("purge", "--tenant", "acme", "--yes", "--json", cwd=root)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["data"]["deleted"]["feedback"] == 1
    left = rows(root)
    assert [r["tenant_id"] for r in left] == [tenant_of(root, "globex")]
    db = (root / "epigram-data" / "metadata.db").read_bytes()
    assert b"refund policy" not in db  # secure_delete: no freed page keeps the text


def test_reserved_path(tmp_path):
    for rel in ("app/routes/feedback.py", "app/routes/feedback/[request_id].py"):
        root = write_app(tmp_path / rel.replace("/", "_"), BASE_TOML, {rel: "async def get() -> dict:\n    return {}\n"})
        with pytest.raises(StartupError, match="reserved"):
            Epigram(root, profile="test").asgi()
