"""t04: POST /quote accepts plan names in any case and rejects unknown plans with 422 (not 500)."""

import pytest

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(("items", "total"), [
    ([{"plan": "Pro", "seats": 2}], 50),
    ([{"plan": "PRO", "seats": 1}, {"plan": "basic", "seats": 3}], 55),
    ([{"plan": "Team", "seats": 1}], 60),
    ([{"plan": "basic", "seats": 3}], 30),
])
async def test_quote_any_case(api_client, items, total):
    resp = await api_client.post("/quote", json={"items": items})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"total_usd": total}


async def test_unknown_plan_is_422(api_client):
    resp = await api_client.post("/quote", json={"items": [{"plan": "enterprise", "seats": 1}]})
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "invalid_request"
