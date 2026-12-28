"""`epigram purge` against real SQLite and real event-log segments.

Requests go through the real pipeline (mock model, `log_prompts = "full"`), so records carry the prompts as the
markers below; extra records are appended with small segments so the tenant's data spans several segments.
`epigram purge` itself runs as a subprocess, as a user runs it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, PipelineHarness, chat_body, read_events, write_app
from epigram import _core
from epigram.storage.eventlog import EvlogSink
from epigram.storage.lock import DataDirInUse, acquire_exclusive, acquire_server
from starlette.testclient import TestClient

EPIGRAM = str(Path(sys.executable).parent / "epigram")
TOML = BASE_TOML + '\n[storage]\nlog_prompts = "full"\n'
TENANTS = ("acme", "globex")
REQUESTS = 3  # per tenant through the pipeline
EXTRA = 40  # per tenant appended directly, over many small segments


def marker(tenant: str, i: int) -> str:
    return f"{tenant}-corpus-marker-{i:03d}"


def epigram(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=dict(os.environ), capture_output=True, text=True,
                          timeout=120)


def purge(root: Path, *extra: str) -> tuple[subprocess.CompletedProcess, dict]:
    res = epigram("purge", "--tenant", "acme", "--json", *extra, cwd=root)
    assert res.stdout.count("\n") == 1, res.stdout + res.stderr
    return res, json.loads(res.stdout)


def data(root: Path) -> Path:
    return root / "epigram-data"


def tenant_ids(root: Path) -> dict[str, str]:
    conn = sqlite3.connect(data(root) / "metadata.db")
    try:
        return {name: tid for tid, name in conn.execute("SELECT id, name FROM tenants")}
    finally:
        conn.close()


def records(root: Path) -> list[dict]:
    return read_events(root)


def segment_files(root: Path) -> list[Path]:
    return sorted((data(root) / "events").glob("*.evlog"))


def snapshot(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in segment_files(root)}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = write_app(tmp_path / "app", TOML, {"app/routes/chat.py": CHAT_ROUTE})
    h = PipelineHarness(root)
    with TestClient(h.app) as client:
        for tenant in TENANTS:
            key = h.key(client, tenant)
            for i in range(REQUESTS):
                r = client.post("/chat", json=chat_body(marker(tenant, i), stream=False),
                                headers={"Authorization": f"Bearer {key}"})
                assert r.status_code == 200, r.text
    ids = tenant_ids(root)
    sink = EvlogSink(data(root) / "events", 600)  # small segments: records spread over many files

    async def write_extra() -> None:
        for i in range(REQUESTS, REQUESTS + EXTRA):
            for tenant in TENANTS:
                sink.write({"request_id": f"req_{tenant}_{i}", "tenant_id": ids[tenant], "route": "/chat",
                            "status": 200, "input": marker(tenant, i)})
        await sink.close()

    import asyncio

    asyncio.run(write_extra())
    assert len(segment_files(root)) > 5
    return root


def acme_count(root: Path) -> int:
    acme = tenant_ids(root)["acme"]
    return sum(1 for r in records(root) if r.get("tenant_id") == acme)


def test_purge_removes_tenant_everywhere(project):
    acme = tenant_ids(project)["acme"]
    before = acme_count(project)
    assert before == REQUESTS + EXTRA
    with_acme = [p.name for p in segment_files(project) if acme.encode() in p.read_bytes()]

    res, obj = purge(project, "--yes")
    assert res.returncode == 0, res.stdout + res.stderr
    assert obj["ok"] is True and obj["diagnostics"] == []
    d = obj["data"]
    assert d["tenant"] == {"id": acme, "name": "acme"} and d["dry_run"] is False
    assert d["records_removed"] == before
    assert d["segments_rewritten"] == len(with_acme) > 1
    assert sorted(s["segment"] for s in d["segments"]) == with_acme
    assert sum(s["records_removed"] for s in d["segments"]) == before

    # Byte scan: the tenant id is in no event file; its corpus markers are in no file of the data directory.
    for p in segment_files(project):
        assert acme.encode() not in p.read_bytes(), p.name
    markers = [marker("acme", i).encode() for i in range(REQUESTS + EXTRA)]
    for p in data(project).rglob("*"):
        if p.is_file():
            body = p.read_bytes()
            assert not any(m in body for m in markers), p
    assert not list((data(project) / "events").glob("*.tmp"))
    assert acme_count(project) == 0


def test_other_tenants_intact(project):
    ids = tenant_ids(project)
    globex_before = [r for r in records(project) if r.get("tenant_id") == ids["globex"]]
    assert len(globex_before) == REQUESTS + EXTRA
    res, _ = purge(project, "--yes")
    assert res.returncode == 0, res.stderr
    after = records(project)
    assert [r for r in after if r.get("tenant_id") == ids["globex"]] == globex_before
    assert all(r.get("tenant_id") != ids["acme"] for r in after)
    # globex keys still authenticate (not revoked); acme keys are revoked.
    conn = sqlite3.connect(data(project) / "metadata.db")
    rows = dict(conn.execute("SELECT tenant_id, revoked_at IS NOT NULL FROM api_keys").fetchall())
    conn.close()
    assert rows == {ids["acme"]: 1, ids["globex"]: 0}


def test_purge_keeps_usage_rows(project):
    acme = tenant_ids(project)["acme"]
    query = ("SELECT u.* FROM usage_daily u JOIN api_keys k ON k.id = u.key_id WHERE k.tenant_id = ? "
             "ORDER BY u.key_id, u.day, u.model, u.route")
    conn = sqlite3.connect(data(project) / "metadata.db")
    usage_before = conn.execute(query, (acme,)).fetchall()
    conn.close()
    assert usage_before  # the pipeline recorded usage for acme
    res, obj = purge(project, "--yes")
    assert res.returncode == 0, res.stderr
    assert obj["data"]["usage_rows_kept"] == len(usage_before)
    assert obj["data"]["keys_revoked"] == 1
    conn = sqlite3.connect(data(project) / "metadata.db")
    assert conn.execute(query, (acme,)).fetchall() == usage_before  # billing aggregates kept
    conn.close()


def test_dry_run_changes_nothing(project):
    before = snapshot(project)
    conn = sqlite3.connect(data(project) / "metadata.db")
    db_before = list(conn.iterdump())
    conn.close()
    res, obj = purge(project, "--dry-run")  # no --yes needed
    assert res.returncode == 0, res.stderr
    assert obj["data"]["dry_run"] is True
    assert obj["data"]["records_removed"] == REQUESTS + EXTRA
    assert obj["data"]["keys_revoked"] == 1
    assert snapshot(project) == before
    conn = sqlite3.connect(data(project) / "metadata.db")
    assert list(conn.iterdump()) == db_before
    conn.close()
    # The real run removes exactly what the dry run counted.
    _, real = purge(project, "--yes")
    for k in ("records_removed", "segments_rewritten", "segments", "keys_revoked", "deleted"):
        assert real["data"][k] == obj["data"][k], k


def test_needs_yes_without_tty(project):
    before = snapshot(project)
    res = epigram("purge", "--tenant", "acme", cwd=project)  # stdin is not a TTY under subprocess
    assert res.returncode == 2 and "--yes" in res.stderr
    assert snapshot(project) == before
    res = epigram("purge", "--tenant", "nobody", "--yes", cwd=project)
    assert res.returncode == 1 and "unknown tenant" in res.stderr


def test_refuses_while_server_runs_f904(project):
    before = snapshot(project)
    server = acquire_server(data(project))  # what `epigram dev` / `epigram run` hold while running
    try:
        res, obj = purge(project, "--yes")
        assert res.returncode == 1
        assert obj["ok"] is False
        assert [d["code"] for d in obj["diagnostics"]] == ["F904"]
        assert snapshot(project) == before
        assert acme_count(project) == REQUESTS + EXTRA
        # A second server on the same data directory may not start either: the server lock is exclusive.
        with pytest.raises(DataDirInUse, match="another epigram server"):
            acquire_server(data(project))
    finally:
        server.release()
    # A server cannot start while a purge holds the lock.
    with acquire_exclusive(data(project)), pytest.raises(DataDirInUse, match="epigram purge"):
        acquire_server(data(project))
    res, obj = purge(project, "--yes")
    assert res.returncode == 0 and obj["data"]["records_removed"] == REQUESTS + EXTRA


def test_corrupt_segment_f903_left_unchanged(project):
    acme = tenant_ids(project)["acme"]
    files = [p for p in segment_files(project) if acme.encode() in p.read_bytes()]
    target = files[len(files) // 2]
    # Corrupt one byte of the first record's JSON: the CRC fails, later records in the segment are valid.
    raw = bytearray(target.read_bytes())
    raw[12] ^= 0x20
    target.write_bytes(bytes(raw))
    corrupted = target.read_bytes()

    res, obj = purge(project, "--yes")
    assert res.returncode == 1, res.stdout + res.stderr
    codes = [d["code"] for d in obj["diagnostics"]]
    assert codes == ["F903", "F901"], obj["diagnostics"]
    assert target.name in obj["diagnostics"][0]["message"]
    assert target.read_bytes() == corrupted  # left unchanged
    for p in segment_files(project):
        if p != target:
            assert acme.encode() not in p.read_bytes(), p.name


CRASH_SCRIPT = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from epigram import _core
    from epigram.cli.main import main

    real = _core.rewrite_segment
    calls = 0

    def crashing(path, offsets):
        global calls
        calls += 1
        if calls == 3:  # the 3rd segment: a new file half written, then the process dies before the rename
            Path(path + ".tmp").write_bytes(b"\\x10\\x00\\x00\\x00half")
            os._exit(9)
        return real(path, offsets)

    _core.rewrite_segment = crashing
    sys.exit(main(sys.argv[1:]))
    """
)


def test_rerun_after_interrupted_purge(project, tmp_path):
    ids = tenant_ids(project)
    globex_before = [r for r in records(project) if r.get("tenant_id") == ids["globex"]]
    script = tmp_path / "crash_purge.py"
    script.write_text(CRASH_SCRIPT, encoding="utf-8")
    res = subprocess.run([sys.executable, str(script), "--root", str(project), "purge", "--tenant", "acme", "--yes"],
                         check=False, capture_output=True, text=True, timeout=120)
    assert res.returncode == 9, res.stdout + res.stderr

    # Every segment is whole (old or new): the reader sees no corruption; part of acme's data is gone.
    left = acme_count(project)
    assert 0 < left < REQUESTS + EXTRA
    assert [r for r in records(project) if r.get("tenant_id") == ids["globex"]] == globex_before
    leftovers = list((data(project) / "events").glob("*.evlog.tmp"))
    assert len(leftovers) == 1
    for p in segment_files(project):
        _core.rewrite_segment(str(p), [])  # no Corrupt raised: no torn segment anywhere

    # The crashed process released the lock with it; the re-run finishes the purge.
    res, obj = purge(project, "--yes")
    assert res.returncode == 0, res.stdout + res.stderr
    assert obj["data"]["records_removed"] == left
    assert acme_count(project) == 0
    assert not list((data(project) / "events").glob("*.tmp"))
    assert [r for r in records(project) if r.get("tenant_id") == ids["globex"]] == globex_before


def test_purge_deletes_stored_secrets(project):
    ids = tenant_ids(project)
    conn = sqlite3.connect(data(project) / "metadata.db")
    # The provider key table (created by the BYOK migration when present). Values are random test bytes.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tenant_secrets (tenant_id TEXT NOT NULL, provider TEXT NOT NULL, "
        "master_key_id TEXT NOT NULL, nonce BLOB NOT NULL, ciphertext BLOB NOT NULL, fingerprint TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (tenant_id, provider))"
    )
    blob = os.urandom(48)
    for tenant in TENANTS:
        conn.execute("INSERT INTO tenant_secrets VALUES (?, 'openai', 'k1', ?, ?, 'sha256:00000000', 't', 't')",
                     (ids[tenant], os.urandom(12), blob if tenant == "acme" else os.urandom(48)))
    conn.commit()
    conn.close()
    res, obj = purge(project, "--yes")
    assert res.returncode == 0, res.stderr
    assert obj["data"]["deleted"]["secrets"] == 1
    conn = sqlite3.connect(data(project) / "metadata.db")
    assert [r[0] for r in conn.execute("SELECT tenant_id FROM tenant_secrets")] == [ids["globex"]]
    conn.close()
    for p in data(project).glob("metadata.db*"):
        assert blob not in p.read_bytes(), p  # secure_delete: the ciphertext is not left in free pages


def test_purge_runs_registered_hooks(project, capsys, monkeypatch):
    from epigram.cli.main import main
    from epigram.storage import lock

    seen: list[tuple[str, bool]] = []

    async def hook(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
        assert data_dir == data(project)
        seen.append((tenant_id, dry_run))
        return 7

    monkeypatch.setitem(lock._HOOKS, "test_rows", hook)
    with pytest.raises(ValueError):
        lock.register_purge_hook("test_rows", lambda *a, **k: None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["--root", str(project), "purge", "--tenant", "acme", "--dry-run", "--json"]) == 0
    assert main(["--root", str(project), "purge", "--tenant", "acme", "--yes"]) == 0
    out = capsys.readouterr().out
    first = json.loads(out.splitlines()[0])
    assert first["data"]["deleted"]["test_rows"] == 7
    assert "test_rows: 7 deleted" in out
    acme = tenant_ids(project)["acme"]
    assert seen == [(acme, True), (acme, False)]
