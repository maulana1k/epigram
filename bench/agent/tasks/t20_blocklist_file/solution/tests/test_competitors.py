import pytest

pytestmark = pytest.mark.anyio


async def test_a_competitor_name_is_rejected(client):
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "what about zorblat?"}]})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "guard_blocked"
