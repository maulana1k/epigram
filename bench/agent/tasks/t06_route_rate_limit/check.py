"""t06: /summarize allows 5 requests per minute per key, then 429 rate_limited with Retry-After; /chat unaffected."""

import pytest
from checklib import key_client

pytestmark = pytest.mark.anyio

BODY = {"prompt": "Some long text to summarize.", "stream": False}
CHAT = {"messages": [{"role": "user", "content": "hi"}], "stream": False}


async def test_sixth_request_is_limited(epigram_app):
    async with key_client(epigram_app, tenant="a") as client:
        for i in range(5):
            resp = await client.post("/summarize", json=BODY)
            assert resp.status_code == 200, f"request {i + 1}: {resp.text}"
        resp = await client.post("/summarize", json=BODY)
        assert resp.status_code == 429, resp.text
        assert resp.json()["error"]["code"] == "rate_limited"
        assert int(resp.headers["Retry-After"]) >= 1
        for _ in range(6):
            assert (await client.post("/chat", json=CHAT)).status_code == 200


async def test_limit_is_per_key(epigram_app):
    async with key_client(epigram_app, tenant="a") as first, key_client(epigram_app, tenant="b") as second:
        for _ in range(5):
            assert (await first.post("/summarize", json=BODY)).status_code == 200
        assert (await first.post("/summarize", json=BODY)).status_code == 429
        assert (await second.post("/summarize", json=BODY)).status_code == 200
