"""`epigram dev` restarts for added, deleted and changed files, and `epigram check` reports paths epigram serves itself."""

import json
import os
import socket
import subprocess
import sys
import time

import httpx
from _harness import write_app
from epigram.cli._reload import changed, snapshot

TOML = "[server]\nport = 8000\n"
ROUTE = "async def get():\n    return {'ok': True}\n"


def test_snapshot_sees_added_changed_and_deleted_files(tmp_path):
    root = write_app(tmp_path / "p", TOML, {"app/routes/a.py": ROUTE})
    first = snapshot(root)
    (root / "app/routes/b.py").write_text(ROUTE)
    (root / "app/routes/notes.txt").write_text("not watched")
    second = snapshot(root)
    assert changed(first, second) == [root / "app/routes/b.py"]
    (root / "app/routes/a.py").unlink()
    (root / "epigram.toml").write_text(TOML + "# changed\n")
    (root / "prompts").mkdir()
    (root / "prompts/x.md").write_text("Hello")
    third = snapshot(root)
    assert changed(second, third) == sorted([root / "app/routes/a.py", root / "epigram.toml", root / "prompts/x.md"])
    assert changed(third, snapshot(root)) == []


def _status(url: str) -> int | None:
    try:
        return httpx.get(url, timeout=2, trust_env=False).status_code
    except httpx.HTTPError:
        return None


def _wait(url: str, status: int) -> int | None:
    seen = None
    for _ in range(150):
        seen = _status(url)
        if seen == status:
            break
        time.sleep(0.1)
    return seen


def test_dev_serves_a_new_route_file_without_a_restart(tmp_path):
    root = write_app(tmp_path / "p", TOML, {"app/routes/a.py": ROUTE})
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "epigram.cli.main", "dev", "--port", str(port)],
        cwd=root, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,  # the output holds the dev key
    )
    try:
        url = f"http://127.0.0.1:{port}"
        assert _wait(f"{url}/a", 401) == 401  # the route exists and asks for a key
        assert _status(f"{url}/b") == 404
        (root / "app/routes/b.py").write_text(ROUTE)
        assert _wait(f"{url}/b", 401) == 401
        (root / "app/routes/b.py").unlink()
        assert _wait(f"{url}/b", 404) == 404
    finally:
        proc.terminate()
        proc.wait(timeout=20)


def test_check_reports_a_reserved_path(tmp_path):
    root = write_app(tmp_path / "p", TOML, {"app/routes/healthz.py": ROUTE, "app/routes/jobs/new.py": ROUTE})
    out = subprocess.run(
        [sys.executable, "-m", "epigram.cli.main", "check", "--json"], cwd=root, capture_output=True, text=True, check=False
    )
    found = [(d["code"], d["file"]) for d in json.loads(out.stdout)["diagnostics"] if d["code"] == "F204"]
    assert out.returncode != 0
    assert sorted(found) == [("F204", "app/routes/healthz.py"), ("F204", "app/routes/jobs/new.py")]
