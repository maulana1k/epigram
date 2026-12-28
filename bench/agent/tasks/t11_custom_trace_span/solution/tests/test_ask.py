import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from epigram.storage import data_dir

pytestmark = pytest.mark.anyio


async def trace_of(app, request_id: str) -> dict:
    """The request's stored trace, read with `epigram traces` from the test app's data directory."""
    await app.sink.flush()
    env = {**os.environ, "EPIGRAM__STORAGE__PATH": str(data_dir(app.config))}
    proc = await asyncio.to_thread(
        subprocess.run,
        [str(Path(sys.executable).parent / "epigram"), "--json", "traces", request_id],
        cwd=app.root, env=env, capture_output=True, text=True, check=True,
    )
    return json.loads(proc.stdout)["data"]["trace"]


async def test_ask_answers(client):
    resp = await client.post("/ask", json={"messages": [{"role": "user", "content": "refund?"}], "stream": False})
    assert resp.status_code == 200
    assert resp.json()["text"] == "Hello from mock"


async def test_lookup_is_its_own_span(client, epigram_app):
    resp = await client.post("/ask", json={"messages": [{"role": "user", "content": "refund?"}], "stream": False})
    assert resp.status_code == 200
    spans = (await trace_of(epigram_app, resp.headers["x-request-id"]))["spans"]
    lookup = next(s for s in spans if s["name"] == "kb.lookup")
    assert lookup["attrs"]["hits"] == 2
    assert spans[lookup["parent"]]["name"] == "epigram.handler"
