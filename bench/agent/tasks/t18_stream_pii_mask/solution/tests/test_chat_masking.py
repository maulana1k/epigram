import pytest

pytestmark = pytest.mark.anyio


async def test_a_number_split_across_deltas_is_masked(client, mock_model):
    mock_model("fast", ["ID 99465426", "04415789 done"])  # synthetic value
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200
    assert "04415789" not in resp.text
