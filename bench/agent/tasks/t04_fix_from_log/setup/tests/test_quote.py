import pytest

pytestmark = pytest.mark.anyio


async def test_quote_basic(client):
    resp = await client.post("/quote", json={"items": [{"plan": "basic", "seats": 3}]})
    assert resp.status_code == 200
    assert resp.json() == {"total_usd": 30}
