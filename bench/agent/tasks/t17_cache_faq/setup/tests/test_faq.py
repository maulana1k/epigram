import pytest

pytestmark = pytest.mark.anyio


async def test_faq_answers(client, mock_model):
    mock_model("fast", ["Open", " 9 to 5"])
    resp = await client.post("/faq", json={"messages": [{"role": "user", "content": "opening hours?"}], "stream": False})
    assert resp.status_code == 200, resp.text
    assert "Open 9 to 5" in resp.text
