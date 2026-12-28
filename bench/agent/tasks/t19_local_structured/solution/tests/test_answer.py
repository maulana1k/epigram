import pytest

pytestmark = pytest.mark.anyio


async def test_answer_is_typed(client, mock_model):
    mock_model("fast", ['{"answer": "Nine to five", "confidence": "high"}'])
    resp = await client.post("/answer", json={"prompt": "When are you open?", "stream": False})
    assert resp.status_code == 200
    assert resp.json()["output"] == {"answer": "Nine to five", "confidence": "high"}


async def test_an_invalid_answer_is_rejected(client, mock_model):
    mock_model("fast", ["not json"])
    resp = await client.post("/answer", json={"prompt": "When are you open?", "stream": False})
    assert resp.status_code == 422
