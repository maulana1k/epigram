import json
import os
from pathlib import Path

import httpx
import pytest
from epigram.testing import make_client, running_app

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parent.parent
ASK = {"messages": [{"role": "user", "content": "How do I get a refund?"}], "stream": False}


async def test_knowledge_base_finds_the_refund_entry():
    from app.services.knowledge_base import KnowledgeBase

    kb = KnowledgeBase()
    hits = await kb.search("How do I get a refund?")
    assert hits and hits[0].startswith("Refunds")
    assert await kb.search("zzz qqq") == []


async def test_chat_streams_the_mock_reply(client, mock_model):
    mock_model("fast", ["Within ", "30 days."])
    resp = await client.post("/chat", json={"messages": ASK["messages"]})
    assert resp.status_code == 200
    events = [b for b in resp.text.split("\n\n") if b.strip()]
    text = "".join(json.loads(b.split("data: ", 1)[1])["text"] for b in events if b.startswith("event: delta"))
    assert text == "Within 30 days."
    assert events[-1].startswith("event: done")


async def test_chat_json_mode(client):
    resp = await client.post("/chat", json=ASK)
    assert resp.status_code == 200
    assert resp.json()["finish_reason"] == "stop"


async def test_chat_requires_a_key(epigram_app):
    transport = httpx.ASGITransport(app=epigram_app.asgi())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as anon:
        resp = await anon.post("/chat", json=ASK)
    assert resp.status_code == 401


@pytest.mark.skipif(
    not (os.environ.get("EPIGRAM_TEST_MODEL") and Path(os.environ["EPIGRAM_TEST_MODEL"]).is_file()),
    reason="EPIGRAM_TEST_MODEL is not set to a GGUF file",
)
async def test_local_profile_answers(tmp_path, monkeypatch):
    monkeypatch.setenv("EPIGRAM__MODELS__FAST__PATH", os.environ["EPIGRAM_TEST_MODEL"])
    async with running_app(ROOT, profile="local", data_dir=tmp_path / "data") as app, make_client(app) as client:
        body = {**ASK, "max_tokens": 16}
        resp = await client.post("/chat", json=body)
    assert resp.status_code == 200
    assert resp.json()["text"]
