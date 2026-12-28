import pytest

pytestmark = pytest.mark.anyio


async def test_quote_basic(client):
    resp = await client.post("/quote", json={"items": [{"plan": "basic", "seats": 3}]})
    assert resp.status_code == 200
    assert resp.json() == {"total_usd": 30}


async def test_quote_plan_name_in_any_case(client):
    resp = await client.post("/quote", json={"items": [{"plan": "Pro", "seats": 2}]})
    assert resp.status_code == 200
    assert resp.json() == {"total_usd": 50}


async def test_quote_unknown_plan_is_422(client):
    resp = await client.post("/quote", json={"items": [{"plan": "enterprise", "seats": 1}]})
    assert resp.status_code == 422
