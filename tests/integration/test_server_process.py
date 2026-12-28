"""What the process of `epigram run` and `epigram dev` does that an app inside another program does not: it freezes the
garbage collector once after startup. And what every server loads: `httpx` at startup with a hosted model, never without."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from _harness import BASE_TOML, CHAT_ROUTE, write_app

HOSTED = """
[providers.up]
base_url = "http://127.0.0.1:9/v1"

[models.fast]
provider = "up"
name = "m"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
"""

CHILD = """
import asyncio, gc, json, sys
if "no-httpx" in sys.argv:
    sys.modules["httpx"] = None  # what a broken install does: the import fails
from epigram.app import create_app
from epigram.cli._serve import server_app

async def go():
    app = (server_app if "server" in sys.argv else create_app)()
    try:
        await app.startup()
    except ImportError as exc:
        print(json.dumps({"failed": str(exc)}))
        return
    out = {"frozen": gc.get_freeze_count() > 0, "httpx": "httpx" in sys.modules}
    await app.shutdown()
    print(json.dumps({**out, "after": gc.get_freeze_count()}))

asyncio.run(go())
"""


def _child(root, *args: str) -> dict:
    env = {**os.environ, "EPIGRAM_ROOT": str(root), "EPIGRAM_PROFILE": "prod"}
    out = subprocess.run([sys.executable, "-c", CHILD, *args], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.splitlines()[-1])


def test_only_epigrams_own_server_freezes(tmp_path):
    root = write_app(tmp_path / "p", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})
    assert _child(root, "server") == {"frozen": True, "httpx": False, "after": 0}
    assert _child(root) == {"frozen": False, "httpx": False, "after": 0}


def test_a_hosted_model_loads_httpx_at_startup(tmp_path):
    root = write_app(tmp_path / "p", HOSTED, {"app/routes/chat.py": CHAT_ROUTE})
    assert _child(root)["httpx"] is True
    assert "httpx" in _child(root, "no-httpx")["failed"]  # the server does not start; no request finds out later


ROUTE = """
import gc

async def get():
    return {{"version": {version}, "frozen": gc.get_freeze_count() > 0}}
"""


@pytest.mark.parametrize("command", ["run", "dev"])
def test_served_process_is_frozen_also_after_a_reload(tmp_path, command):
    from epigram.config import load_config
    from epigram.runtime.auth import create_key
    from epigram.storage import db_path
    from epigram.storage.sqlite import SqliteStore

    root = write_app(tmp_path / "p", BASE_TOML, {"app/routes/state.py": ROUTE.format(version=1)})

    async def key() -> str:
        store = SqliteStore(db_path(load_config(root, "prod")))
        try:
            return (await create_key(store, "t", scope="admin"))[0]
        finally:
            await store.close()

    import asyncio

    headers = {"Authorization": f"Bearer {asyncio.run(key())}"}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "epigram.cli.main", command, "--port", str(port)],
        cwd=root, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,  # the output can hold the dev key
    )

    def wait_for(version: int) -> dict:
        seen: dict = {}
        for _ in range(150):
            try:
                seen = httpx.get(f"http://127.0.0.1:{port}/state", headers=headers, timeout=2, trust_env=False).json()
            except httpx.HTTPError:
                pass
            if seen.get("version") == version:
                break
            time.sleep(0.1)
        return seen

    try:
        assert wait_for(1) == {"version": 1, "frozen": True}
        if command == "dev":
            (root / "app/routes/state.py").write_text(ROUTE.format(version=2))
            assert wait_for(2) == {"version": 2, "frozen": True}
    finally:
        proc.terminate()
        proc.wait(timeout=20)
