"""How to test an epigram app.

Tests are async functions marked with `pytest.mark.anyio` (no pytest-asyncio needed). Fixtures from epigram.testing:

- `epigram_app`: your app, started with the `test` profile and a temporary data directory.
- `client`: an httpx.AsyncClient bound to the app, sending an admin API key.
- `mock_model(name, script)`: replace a configured model with a scripted one. `script` is a list of text pieces
  (str) or `epigram.Delta` objects; text pieces are followed by a normal "stop" finish.
"""

import json

import pytest

pytestmark = pytest.mark.anyio


async def test_chat_returns_json(client):
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["text"] == "Hello from mock"
    assert body["finish_reason"] == "stop"


async def test_chat_streams_scripted_reply(client, mock_model):
    for name in ("fast", "fast_next"):  # the test tenant may be one of the canary's
        mock_model(name, ["Hel", "lo!"])
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 200
    events = [block for block in resp.text.split("\n\n") if block.strip()]
    deltas = [json.loads(b.split("data: ", 1)[1])["text"] for b in events if b.startswith("event: delta")]
    assert "".join(deltas) == "Hello!"
    assert events[-1].startswith("event: done")
