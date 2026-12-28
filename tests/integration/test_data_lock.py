"""Data directory lock : one server per data directory.

The event log has one writer, so a running server holds `<data>/.lock` exclusively. A second server on the same
data directory fails at startup with F904, `epigram purge` is refused while a server runs and a server is refused
while a purge runs, and read-only CLI commands still work while a server runs. The CLI runs as a real
subprocess, so the lock is checked across processes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, write_app
from epigram.app import Epigram
from epigram.errors import StartupError
from epigram.storage import data_dir
from epigram.storage.lock import LOCK_FILE, DataDirInUse, acquire_exclusive, acquire_server
from starlette.testclient import TestClient

EPIGRAM = str(Path(sys.executable).parent / "epigram")


def epigram(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=dict(os.environ), capture_output=True, text=True,
                          timeout=120)


def envelope(res: subprocess.CompletedProcess) -> dict:
    assert res.stdout.count("\n") == 1, res.stdout + res.stderr
    return json.loads(res.stdout)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})


def test_second_server_same_data_dir_fails_f904(root):
    first, second = Epigram(root, profile="test"), Epigram(root, profile="test")
    with TestClient(first.asgi()):
        with pytest.raises(StartupError, match="F904") as info, TestClient(second.asgi()):
            pass
        assert info.value.diagnostic.code == "F904"
        assert "another epigram server" in str(info.value)
        assert f"pid={os.getpid()}" in str(info.value)  # names the holder
        assert second.store is None and second.sink is None  # nothing opened
    # After the first server stops, the second starts.
    with TestClient(second.asgi()) as client:
        assert client.get("/healthz").status_code == 200


def test_cli_server_refused_while_server_runs(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()):
        res = epigram("run", "--port", "0", cwd=root)  # refused before the port is bound
        assert res.returncode == 1
        assert "F904" in res.stderr and "another epigram server" in res.stderr
        res = epigram("dev", "--port", "0", cwd=root)
        assert res.returncode == 1 and "F904" in res.stderr


def test_workers_above_one_refused(root):
    res = epigram("run", "--workers", "2", "--port", "0", cwd=root)
    assert res.returncode == 1
    assert "F904" in res.stderr and "--workers 2" in res.stderr


def test_read_commands_work_while_server_runs(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        res = epigram("keys", "create", "--tenant", "acme", "--json", cwd=root)
        assert res.returncode == 0, res.stderr
        raw = envelope(res)["data"]["key"]
        r = client.post("/chat", json=chat_body("hello", stream=False), headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 200, r.text
        client.portal.call(app.sink.flush)  # type: ignore[union-attr]  (the record reaches the segment file)
        for args in (("logs", "tail"), ("costs",), ("keys", "list"), ("byok", "list"), ("routes",)):
            res = epigram(*args, "--json", cwd=root)
            assert res.returncode == 0, (args, res.stdout, res.stderr)
            assert envelope(res)["ok"] is True, args
        logs = envelope(epigram("logs", "tail", "--json", cwd=root))["data"]
        assert logs, "the record written by the running server is readable"


def test_purge_and_server_exclude_each_other(root):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()):
        res = epigram("purge", "--tenant", "acme", "--yes", "--json", cwd=root)
        assert res.returncode == 1
        assert [d["code"] for d in envelope(res)["diagnostics"]] == ["F904"]
    with acquire_exclusive(data_dir(app.config)):
        with pytest.raises(StartupError, match="epigram purge"), TestClient(Epigram(root, profile="test").asgi()):
            pass
        res = epigram("run", "--port", "0", cwd=root)
        assert res.returncode == 1 and "epigram purge" in res.stderr


def test_lock_released_on_shutdown_and_holder_recorded(root):
    app = Epigram(root, profile="test")
    path = data_dir(app.config) / LOCK_FILE
    with TestClient(app.asgi()):
        assert path.read_text().strip() == f"server pid={os.getpid()}"
    with acquire_server(data_dir(app.config)) as lock:
        assert lock.held and lock.exclusive
        with pytest.raises(DataDirInUse):
            acquire_exclusive(data_dir(app.config))
    assert not lock.held
    acquire_exclusive(data_dir(app.config)).release()
