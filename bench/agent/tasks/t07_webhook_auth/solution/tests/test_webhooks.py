import httpx
import pytest

pytestmark = pytest.mark.anyio

EVENT = {"event": "payment.succeeded", "payment_id": "pay_1"}


async def test_webhook_counts(client):
    assert (await client.post("/webhooks/payments", json=EVENT)).json() == {"received": True}
    resp = await client.get("/webhooks/payments")
    assert resp.json() == {"counts": {"payment.succeeded": 1}}


async def test_webhook_needs_a_key(epigram_app):
    transport = httpx.ASGITransport(app=epigram_app.asgi())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as anon:
        assert (await anon.post("/webhooks/payments", json=EVENT)).status_code == 401
