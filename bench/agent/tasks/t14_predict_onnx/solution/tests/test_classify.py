import pytest

pytestmark = pytest.mark.anyio


async def test_classify_returns_scores_and_label(client):
    resp = await client.post("/classify", json={"features": [0.5, -1.0, 0.25, 2.0]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    scores = body["output"]["scores"]
    assert len(scores) == 3
    assert body["output"]["label"] == scores.index(max(scores))
    assert body["cost_usd"] == pytest.approx(0.0001)


async def test_classify_rejects_bad_body(client):
    assert (await client.post("/classify", json={"features": [1, 2]})).status_code == 422
    assert (await client.post("/classify", json={"x": [1, 2, 3, 4]})).status_code == 422
