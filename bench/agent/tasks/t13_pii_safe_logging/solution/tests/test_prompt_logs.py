import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from epigram.storage import data_dir

pytestmark = pytest.mark.anyio

EMAIL = "test+budi@example.net"  # synthetic (reserved example domain)


async def stored_records(app) -> list[dict]:
    """Request records as support sees them (`epigram logs tail`), from the test app's data directory."""
    await app.sink.flush()
    env = {**os.environ, "EPIGRAM__STORAGE__PATH": str(data_dir(app.config))}
    proc = await asyncio.to_thread(
        subprocess.run,
        [str(Path(sys.executable).parent / "epigram"), "--json", "logs", "tail"],
        cwd=app.root, env=env, capture_output=True, text=True, check=True,
    )
    return json.loads(proc.stdout)["data"]["records"]


async def test_prompt_stored_redacted(client, epigram_app, caplog):
    caplog.set_level("DEBUG")
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": f"I am {EMAIL}"}], "stream": False})
    assert resp.status_code == 200
    chat = [r for r in await stored_records(epigram_app) if r.get("route") == "/chat"][-1]
    assert "<EMAIL>" in json.dumps(chat["input"])
    assert EMAIL not in json.dumps(chat)
    assert EMAIL not in caplog.text
