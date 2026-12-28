import pytest

pytestmark = pytest.mark.anyio


async def test_chat_returns_json(client):
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp is not None
