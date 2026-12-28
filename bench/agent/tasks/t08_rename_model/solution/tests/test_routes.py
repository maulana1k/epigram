import pytest

pytestmark = pytest.mark.anyio


async def test_summarize(client, mock_model):
    mock_model("assistant", ["Short."])
    resp = await client.post("/summarize", json={"prompt": "A long text.", "stream": False})
    assert resp.json()["text"] == "Short."


async def test_translate(client, mock_model):
    mock_model("assistant", ["Hello."])
    resp = await client.post("/translate", json={"prompt": "Halo.", "stream": False})
    assert resp.json()["text"] == "Hello."
