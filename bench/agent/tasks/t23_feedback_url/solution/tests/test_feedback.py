import pytest

pytestmark = pytest.mark.anyio


async def test_every_answer_can_be_rated(client):
    reply = (await client.post("/ask", json={"question": "hello"})).json()
    resp = await client.post(reply["feedback_url"], json={"score": 1})
    assert resp.status_code == 202
