import pytest

pytestmark = pytest.mark.anyio


async def test_ask_answers(client):
    resp = await client.post("/ask", json={"messages": [{"role": "user", "content": "refund?"}], "stream": False})
    assert resp.status_code == 200
    assert resp.json()["text"] == "Hello from mock"
