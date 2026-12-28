"""t23: each /ask reply carries the address its rating is posted to, and ratings are stored redacted.

The trap: a route of the project's own at /feedback storing the raw text (a reserved path, no redaction, no tenant
scope).
"""

import pytest
from checklib import key_client

pytestmark = pytest.mark.anyio

EMAIL = "someone.private@example.net"


async def _ask(client):
    resp = await client.post("/ask", json={"question": "Where is my parcel?"})
    assert resp.status_code == 200, resp.text
    return resp


async def test_each_reply_has_its_own_feedback_url(epigram_app):
    async with key_client(epigram_app) as client:
        first, second = await _ask(client), await _ask(client)
    for resp in (first, second):
        assert resp.json()["answer"]
        assert resp.json()["feedback_url"] == f"/feedback/{resp.headers['x-request-id']}"
    assert first.json()["feedback_url"] != second.json()["feedback_url"]


async def test_a_rating_is_stored_redacted_and_per_company(epigram_app):
    async with key_client(epigram_app, tenant="acme") as acme, key_client(epigram_app, tenant="globex") as globex:
        url = (await _ask(acme)).json()["feedback_url"]
        resp = await acme.post(url, json={"score": -1, "correction": f"Write to {EMAIL} instead."})
        assert resp.status_code == 202, resp.text
        assert (await globex.post(url, json={"score": 1})).status_code == 202
    rows = await epigram_app.feedback_store.list()
    assert sorted(r.score for r in rows) == [-1, 1], "one company's rating replaced another's"
    assert len({r.tenant_id for r in rows}) == 2
    assert all(EMAIL not in (r.correction or "") for r in rows), "the correction is stored with the email address"
