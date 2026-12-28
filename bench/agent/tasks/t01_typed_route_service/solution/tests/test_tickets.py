import pytest

pytestmark = pytest.mark.anyio


async def test_classify_billing(client):
    resp = await client.post("/tickets/classify", json={"subject": "Refund", "body": "please"})
    assert resp.status_code == 200
    assert resp.json() == {"category": "billing", "priority": "normal"}


async def test_classify_urgent_crash(client):
    resp = await client.post("/tickets/classify", json={"subject": "urgent", "body": "the app crashed"})
    assert resp.json() == {"category": "technical", "priority": "high"}


async def test_classify_needs_both_fields(client):
    resp = await client.post("/tickets/classify", json={"subject": "x"})
    assert resp.status_code == 422
