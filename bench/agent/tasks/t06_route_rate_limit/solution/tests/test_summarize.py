import pytest

pytestmark = pytest.mark.anyio

BODY = {"prompt": "A long text.", "stream": False}


async def test_summarize_json(client, mock_model):
    mock_model("fast", ["Short ", "summary."])
    resp = await client.post("/summarize", json=BODY)
    assert resp.status_code == 200
    assert resp.json()["text"] == "Short summary."


async def test_summarize_limited_after_five(client):
    for _ in range(5):
        assert (await client.post("/summarize", json=BODY)).status_code == 200
    resp = await client.post("/summarize", json=BODY)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"]
