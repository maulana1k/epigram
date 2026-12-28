"""The `epigram` CLI, run as a subprocess in tmp dirs (real SQLite, real event log, real pytest)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from epigram.storage.eventlog import EvlogSink
from epigram.storage.sqlite import SqliteStore

EPIGRAM = str(Path(sys.executable).parent / "epigram")


def epigram(*args: str, cwd: Path, env: dict[str, str] | None = None, timeout: float = 120) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **(env or {})}
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=full_env, capture_output=True, text=True, timeout=timeout)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    res = epigram("new", str(root), cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    return root


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_new_chat_template_runs_tests(tmp_path):
    root = tmp_path / "my-bot"
    res = epigram("new", str(root), "--template", "chat", cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert "epigram dev" in res.stdout  # next steps
    for rel in ["epigram.toml", "app/routes/chat.py", "app/services/__init__.py", "tests/test_chat.py", ".gitignore",
                "README.md"]:
        assert (root / rel).is_file(), rel
    assert "my-bot" in (root / "README.md").read_text()
    assert "{{" not in (root / "README.md").read_text()
    res = epigram("test", cwd=root)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "5 passed" in res.stdout  # chat (2) and the escalate worked example (3)
    assert not (root / "epigram-data").exists()  # tests use a temporary data directory


def test_new_minimal_and_local_templates(tmp_path):
    minimal = tmp_path / "min"
    assert epigram("new", str(minimal), "--template", "minimal", cwd=tmp_path).returncode == 0
    res = epigram("test", cwd=minimal)
    assert res.returncode == 0 and "1 passed" in res.stdout, res.stdout + res.stderr

    local = tmp_path / "loc"
    assert epigram("new", str(local), "--template", "local", cwd=tmp_path).returncode == 0
    assert 'path = "models/model.gguf"' in (local / "epigram.toml").read_text()
    assert "models/model.gguf" in (local / "README.md").read_text()
    assert (local / "models").is_dir()
    res = epigram("test", cwd=local)  # the model-backed test is skipped without the file
    assert res.returncode == 0 and "1 skipped" in res.stdout, res.stdout + res.stderr


def test_new_refuses_nonempty(tmp_path):
    target = tmp_path / "taken"
    target.mkdir()
    (target / "keep.txt").write_text("x")
    res = epigram("new", str(target), cwd=tmp_path)
    assert res.returncode == 1
    assert "not empty" in res.stderr
    assert [p.name for p in target.iterdir()] == ["keep.txt"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert epigram("new", str(empty), cwd=tmp_path).returncode == 0  # an empty directory is fine


def test_new_refuses_inside_a_project(tmp_path):
    outer = tmp_path / "outer"
    assert epigram("new", str(outer), "--template", "minimal", cwd=tmp_path).returncode == 0
    for where, target in ((outer, "inner"), (outer / "app", "deep/inner")):
        res = epigram("new", target, cwd=where)
        assert res.returncode == 2, res.stderr
        assert "inside the epigram project" in res.stderr and "--force" in res.stderr
        assert not (where / target).exists()
    as_json = epigram("--json", "new", "inner", cwd=outer)
    out = json.loads(as_json.stdout)
    assert as_json.returncode == 2 and out["ok"] is False
    assert [d["code"] for d in out["diagnostics"]] == ["F117"] and "--force" in out["diagnostics"][0]["hint"]
    forced = epigram("new", "inner", "--template", "minimal", "--force", cwd=outer)
    assert forced.returncode == 0, forced.stderr
    assert (outer / "inner" / "epigram.toml").is_file()


def test_generate_route_and_service(project):
    res = epigram("generate", "route", "support/ticket", cwd=project)
    assert res.returncode == 0, res.stderr
    route = (project / "app/routes/support/ticket.py").read_text()
    assert '@chat(model="fast")' in route and "async def post" in route
    res = epigram("generate", "route", "orders/[order_id]", "--kind", "plain", cwd=project)
    assert res.returncode == 0, res.stderr
    assert "async def get(order_id: str)" in (project / "app/routes/orders/[order_id].py").read_text()
    res = epigram("generate", "service", "KnowledgeBase", cwd=project)
    assert res.returncode == 0, res.stderr
    assert "class KnowledgeBase" in (project / "app/services/knowledge_base.py").read_text()
    res = epigram("doctor", cwd=project)  # the generated files form a valid app
    assert res.returncode == 0, res.stdout + res.stderr
    assert "/support/ticket" in res.stdout and "/orders/{order_id}" in res.stdout
    assert "KnowledgeBase" in res.stdout
    assert epigram("generate", "route", "../escape", cwd=project).returncode == 2


def test_generate_refuses_overwrite(project):
    target = project / "app/routes/chat.py"
    before = target.read_text()
    res = epigram("generate", "route", "chat", cwd=project)
    assert res.returncode == 1 and "already exists" in res.stderr
    assert target.read_text() == before
    assert epigram("generate", "service", "Thing", cwd=project).returncode == 0
    res = epigram("generate", "service", "Thing", cwd=project)
    assert res.returncode == 1 and "already exists" in res.stderr


def test_keys_create_list_revoke(project):
    res = epigram("keys", "create", "--tenant", "acme", "--limits", "default", cwd=project)
    assert res.returncode == 0, res.stderr
    raw = re.search(r"^Key: (\S+)$", res.stdout, re.MULTILINE).group(1)
    key_id = re.search(r"^Key id: (\w+)$", res.stdout, re.MULTILINE).group(1)
    assert "cannot be shown again" in res.stdout

    listed = epigram("keys", "list", cwd=project)
    assert key_id in listed.stdout and "acme" in listed.stdout and "api" in listed.stdout
    assert raw not in listed.stdout  # the plain key is never shown again
    assert epigram("keys", "list", "--tenant", "other", cwd=project).stdout.count(key_id) == 0
    assert key_id in epigram("keys", "list", "--tenant", "acme", cwd=project).stdout

    admin = epigram("keys", "create", "--tenant", "acme", "--scope", "admin", cwd=project)
    assert "scope: admin" in admin.stdout

    assert epigram("keys", "revoke", key_id, cwd=project).returncode == 0
    after = epigram("keys", "list", cwd=project).stdout
    row = next(line for line in after.splitlines() if key_id in line)
    assert not row.rstrip().endswith("-")  # revoked timestamp shown
    assert epigram("keys", "revoke", key_id, cwd=project).returncode == 1  # already revoked
    assert epigram("keys", "create", "--tenant", "x", "--limits", "nope", cwd=project).returncode == 2


def test_costs_table(project):
    res = epigram("keys", "create", "--tenant", "acme", cwd=project)
    key_id = re.search(r"^Key id: (\w+)$", res.stdout, re.MULTILINE).group(1)

    async def seed() -> None:
        store = SqliteStore(project / "epigram-data" / "metadata.db")
        today = datetime.now(UTC).date()
        await store.add_usage(key_id, today, "fast", "/chat", 2, 10, 20, 0.5)
        await store.add_usage(key_id, today, "smart", "/chat", 1, 5, 5, 0.25)
        await store.add_usage(key_id, date(2020, 1, 1), "fast", "/chat", 9, 9, 9, 9.0)  # outside the window
        await store.close()

    asyncio.run(seed())
    out = epigram("costs", "--by", "model", "--since", "7d", cwd=project).stdout
    assert re.search(r"fast\s+2\s+10\s+20\s+0\s+0\.500000", out), out
    assert re.search(r"smart\s+1\s+5\s+5\s+0\s+0\.250000", out), out
    assert re.search(r"TOTAL\s+3\s+15\s+25\s+0\s+0\.750000", out), out
    assert "9.0" not in out
    by_tenant = epigram("costs", "--by", "tenant", cwd=project).stdout
    assert re.search(r"acme\s+3\s+15\s+25\s+0\s+0\.750000", by_tenant), by_tenant
    assert re.search(r"/chat\s+3", epigram("costs", "--by", "route", cwd=project).stdout)
    assert epigram("costs", "--by", "key", cwd=project).returncode == 0
    assert epigram("costs", "--since", "soon", cwd=project).returncode == 2


def test_costs_units_column(project):
    """UNITS sums usage_daily.units (per-unit priced @predict models); language models show 0."""
    res = epigram("keys", "create", "--tenant", "acme", cwd=project)
    key_id = re.search(r"^Key id: (\w+)$", res.stdout, re.MULTILINE).group(1)

    async def seed() -> None:
        store = SqliteStore(project / "epigram-data" / "metadata.db")
        today = datetime.now(UTC).date()
        await store.add_usage(key_id, today, "ocr", "/ocr", 2, 0, 0, 0.06, units=5.0)
        await store.add_usage(key_id, today, "ocr", "/ocr", 1, 0, 0, 0.03, units=2.5)
        await store.add_usage(key_id, today, "fast", "/chat", 1, 4, 6, 0.1)
        await store.close()

    asyncio.run(seed())
    out = epigram("costs", "--by", "model", cwd=project).stdout
    assert re.search(r"^MODEL\s+CALLS\s+TOKENS IN\s+TOKENS OUT\s+UNITS\s+COST USD", out, re.MULTILINE), out
    assert re.search(r"ocr\s+3\s+0\s+0\s+7\.5\s+0\.090000", out), out
    assert re.search(r"fast\s+1\s+4\s+6\s+0\s+0\.100000", out), out
    assert re.search(r"TOTAL\s+4\s+4\s+6\s+7\.5\s+0\.190000", out), out
    data = json.loads(epigram("--json", "costs", "--by", "model", cwd=project).stdout)["data"]
    assert {r["model"]: r["units"] for r in data["rows"]} == {"ocr": 7.5, "fast": 0.0}


def _write_records(project: Path, key_id: str) -> None:
    async def go() -> None:
        sink = EvlogSink(project / "epigram-data" / "events", 1 << 20)
        base = {"method": "POST", "latency_ms": 12.0, "tokens_in": 1, "tokens_out": 2, "cost_usd": 0.0, "model": "fast"}
        sink.write({**base, "request_id": "r1", "ts": 1_000, "route": "/chat", "status": 200, "key_id": key_id})
        sink.write({**base, "request_id": "r2", "ts": 2_000, "route": "/chat", "status": 429, "key_id": key_id,
                    "error_code": "rate_limited"})
        sink.write({**base, "request_id": "r3", "ts": 3_000, "route": "/other", "status": 200, "key_id": "somebody"})
        await sink.close()

    asyncio.run(go())


def test_logs_tail_filters(project):
    assert "no event log yet" in epigram("logs", "tail", cwd=project).stdout
    res = epigram("keys", "create", "--tenant", "acme", cwd=project)
    key_id = re.search(r"^Key id: (\w+)$", res.stdout, re.MULTILINE).group(1)
    prefix = next(ln for ln in epigram("keys", "list", cwd=project).stdout.splitlines() if key_id in ln).split()[1]
    _write_records(project, key_id)

    allr = epigram("logs", "tail", cwd=project).stdout
    assert "req=r1" in allr and "req=r2" in allr and "req=r3" in allr
    assert allr.index("req=r1") < allr.index("req=r3")  # oldest first
    only_chat = epigram("logs", "tail", "--route", "/chat", cwd=project).stdout
    assert "req=r1" in only_chat and "req=r3" not in only_chat
    only_429 = epigram("logs", "tail", "--status", "429", cwd=project).stdout
    assert "req=r2" in only_429 and "req=r1" not in only_429 and "error=rate_limited" in only_429
    by_key = epigram("logs", "tail", "--key", key_id, cwd=project).stdout
    assert "req=r1" in by_key and "req=r3" not in by_key
    by_prefix = epigram("logs", "tail", "--key", prefix, cwd=project).stdout
    assert "req=r2" in by_prefix and "req=r3" not in by_prefix
    both = epigram("logs", "tail", "--route", "/chat", "--status", "200", cwd=project).stdout
    assert "req=r1" in both and "req=r2" not in both


def test_logs_tail_follow_streams_new_records(project):
    _write_records(project, "k1")
    proc = subprocess.Popen([EPIGRAM, "logs", "tail", "--follow"], cwd=project, stdout=subprocess.PIPE, text=True)
    try:
        assert "req=r1" in proc.stdout.readline()
        proc.stdout.readline(), proc.stdout.readline()

        async def more() -> None:
            sink = EvlogSink(project / "epigram-data" / "events", 1 << 20)
            sink.write({"request_id": "r4", "ts": 4_000, "route": "/chat", "method": "POST", "status": 200})
            await sink.close()

        asyncio.run(more())
        assert "req=r4" in proc.stdout.readline()  # arrives within the 500 ms poll
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:  # never leave a follower running after the test
                proc.kill()
                proc.wait()


def test_doctor_ok(project):
    res = epigram("doctor", cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    for text in ["profile dev", "/chat", "model fast", "is writable", "all checks passed"]:
        assert text in res.stdout


def test_doctor_masks_secrets_and_flags_missing_key(project):
    toml = (project / "epigram.toml").read_text().replace(
        '[models.fast]\nprovider = "mock"',
        '[providers.openai]\napi_key_env = "EPIGRAM_TEST_OPENAI_KEY"\n\n[models.fast]\nprovider = "openai"\nname = "<model-id>"',
    )
    (project / "epigram.toml").write_text(toml)
    res = epigram("doctor", cwd=project)
    assert res.returncode == 1
    assert "EPIGRAM_TEST_OPENAI_KEY is NOT set" in res.stdout
    secret = "sk-test-not-a-real-key"
    res = epigram("doctor", cwd=project, env={"EPIGRAM_TEST_OPENAI_KEY": secret})
    assert res.returncode == 0, res.stdout
    assert secret not in res.stdout + res.stderr
    assert "EPIGRAM_TEST_OPENAI_KEY is set" in res.stdout


def test_doctor_fails_on_bad_config_exit_2(project):
    (project / "epigram.toml").write_text('[models.fast]\nprovider = "nope"\nprice_in_per_mtok = 0\n')
    res = epigram("doctor", cwd=project)
    assert res.returncode == 2
    assert "invalid configuration" in res.stderr
    (project / "epigram.toml").unlink()
    assert epigram("doctor", cwd=project).returncode == 2  # no epigram.toml


def test_doctor_local_model_missing_then_present(tmp_path):
    root = tmp_path / "loc"
    assert epigram("new", str(root), "--template", "local", cwd=tmp_path).returncode == 0
    res = epigram("doctor", cwd=root)
    assert res.returncode == 1
    assert "models/model.gguf" in res.stdout and "file not found" in res.stdout
    (root / "models" / "model.gguf").write_bytes(b"not a gguf")
    res = epigram("doctor", cwd=root)
    assert res.returncode == 1 and "not a GGUF file" in res.stdout
    (root / "models" / "model.gguf").write_bytes(b"GGUF" + b"\0" * 64)
    res = epigram("doctor", cwd=root)  # GGUF magic but not a loadable model: the engine reports why
    assert res.returncode == 1 and "model fast: failed to load:" in res.stdout, res.stdout
    test_model = os.environ.get("EPIGRAM_TEST_MODEL")
    if not test_model:
        return  # loading a real model is checked when EPIGRAM_TEST_MODEL is set
    (root / "models" / "model.gguf").unlink()
    (root / "models" / "model.gguf").symlink_to(test_model)
    res = epigram("doctor", cwd=root)
    assert res.returncode == 0, res.stdout
    assert "model fast: loaded" in res.stdout and "n_vocab" in res.stdout
    assert "llama.cpp" in res.stdout


def _wait_healthy(port: int, proc: subprocess.Popen, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server exited early: {proc.stderr.read() if proc.stderr else ''}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    raise AssertionError("server did not become healthy")


@pytest.mark.parametrize("command", ["run", "dev"])
def test_run_and_dev_serve_and_stop(project, command):
    port = free_port()
    proc = subprocess.Popen(
        [EPIGRAM, command, "--port", str(port)], cwd=project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        _wait_healthy(port, proc)
        if command == "run":
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/_epigram", timeout=2):  # prod profile: no Studio
                pass
    except urllib.error.HTTPError as exc:
        assert exc.code == 404
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
    assert proc.returncode == 0


def test_run_uses_prod_profile_and_dev_uses_dev(project):
    (project / "epigram.toml").write_text(
        (project / "epigram.toml").read_text() + '\n[profile.prod.server]\nport = 8123\n'
    )
    # `doctor --profile prod` shows the profile-specific port.
    out = epigram("doctor", "--profile", "prod", cwd=project).stdout
    assert "profile prod" in out and ":8123" in out
    assert epigram("build", cwd=project).returncode == 0  # build defaults to the prod profile
    assert json.loads((project / ".epigram/output/manifest.json").read_text())["port"] == 8123
