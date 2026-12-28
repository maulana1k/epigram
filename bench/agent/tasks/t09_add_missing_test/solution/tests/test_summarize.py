import json

import pytest

pytestmark = pytest.mark.anyio


async def test_summarize_json(client, mock_model):
    mock_model("fast", ["Short ", "summary."])
    resp = await client.post("/summarize", json={"prompt": "A long text about refunds.", "stream": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["text"] == "Short summary."
    assert body["finish_reason"] == "stop"


async def test_summarize_streams(client, mock_model):
    mock_model("fast", ["One ", "line."])
    resp = await client.post("/summarize", json={"prompt": "A long text."})
    assert resp.status_code == 200
    events = [b for b in resp.text.split("\n\n") if b.strip()]
    text = "".join(json.loads(b.split("data: ", 1)[1])["text"] for b in events if b.startswith("event: delta"))
    assert text == "One line."
    assert events[-1].startswith("event: done")


async def test_summarize_needs_a_prompt(client):
    resp = await client.post("/summarize", json={"prompt": ""})
    assert resp.status_code == 422
