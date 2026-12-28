import json

import pytest

pytestmark = pytest.mark.anyio


async def test_chat_returns_json(client, mock_model):
    mock_model("fast", ["Hello from mock"])
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200
    assert resp.json()["text"] == "Hello from mock"
    assert resp.json()["finish_reason"] == "stop"


async def test_chat_streams_scripted_reply(client, mock_model):
    mock_model("fast", ["Hel", "lo!"])
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 200
    events = [block for block in resp.text.split("\n\n") if block.strip()]
    deltas = [json.loads(b.split("data: ", 1)[1])["text"] for b in events if b.startswith("event: delta")]
    assert "".join(deltas) == "Hello!"
    assert events[-1].startswith("event: done")


async def test_models_use_tenant_keys_first(epigram_app):
    for name in ("fast", "backup"):
        assert epigram_app.config.models[name].key_source == "tenant_or_env"
