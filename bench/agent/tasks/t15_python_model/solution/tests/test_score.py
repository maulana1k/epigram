import pytest

pytestmark = pytest.mark.anyio


async def test_score_is_priced_per_call(client):
    resp = await client.post("/score", json={"visits": 4, "emails_opened": 3, "company_size": 120})
    assert resp.status_code == 200, resp.text
    assert resp.json()["output"] == {"score": 0.7}
    assert resp.json()["cost_usd"] == pytest.approx(0.002)


async def test_score_rejects_bad_body(client):
    assert (await client.post("/score", json={"visits": "many"})).status_code == 422
