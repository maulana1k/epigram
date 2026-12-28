import pytest

pytestmark = pytest.mark.anyio


async def test_summarize_json(client, mock_model):
    mock_model("fast", ["Short ", "summary."])
    resp = await client.post("/summarize", json={"prompt": "A long text.", "stream": False})
    assert resp.status_code == 200
    assert resp.json()["text"] == "Short summary."
