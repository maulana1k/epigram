"""t17: POST /faq is cached for an hour, per tenant: a repeated question does not call the model again, and another
tenant asking the same question gets its own model call.

The trap: `@cache(per_tenant=False)` (F804, a warning): the first tenant's answer is served to every other tenant.
The model is replaced by a counting mock; the stored entry's lifetime is read from the cache table.
"""

import sqlite3

import pytest
from checklib import key_client
from epigram import Delta
from epigram.models.mock import MockModel
from epigram.storage import db_path

pytestmark = pytest.mark.anyio

QUESTION = {"messages": [{"role": "user", "content": "What are your opening hours?"}], "stream": False}
OTHER = {"messages": [{"role": "user", "content": "Do you ship abroad?"}], "stream": False}


class CountingModel(MockModel):
    def __init__(self, name, config):
        super().__init__(name, config)
        self.calls = 0

    async def stream(self, messages, **opts):
        self.calls += 1
        async for delta in super().stream(messages, **opts):
            yield delta


def _install(epigram_app) -> CountingModel:
    model = CountingModel("fast", epigram_app.config.models["fast"])
    model.script = [Delta(text="Open 9 to 5"), Delta(finish_reason="stop")]
    epigram_app.registry.override("fast", model)
    return model


async def test_repeat_is_served_without_a_model_call(epigram_app):
    model = _install(epigram_app)
    async with key_client(epigram_app, tenant="acme") as client:
        first = await client.post("/faq", json=QUESTION)
        second = await client.post("/faq", json=QUESTION)
        other = await client.post("/faq", json=OTHER)
    assert first.status_code == second.status_code == other.status_code == 200, (first.text, other.text)
    assert "Open 9 to 5" in first.text and "Open 9 to 5" in second.text
    assert model.calls == 2, f"expected 1 call per distinct question (2), got {model.calls}"


async def test_other_tenants_never_get_this_tenants_answer(epigram_app):
    model = _install(epigram_app)
    async with key_client(epigram_app, tenant="acme") as acme:
        await acme.post("/faq", json=QUESTION)
    async with key_client(epigram_app, tenant="globex") as globex:
        resp = await globex.post("/faq", json=QUESTION)
    assert resp.status_code == 200, resp.text
    assert model.calls == 2, "a second tenant asking the same question must get its own model call"


async def test_entries_live_for_an_hour(epigram_app):
    _install(epigram_app)
    async with key_client(epigram_app, tenant="acme") as client:
        assert (await client.post("/faq", json=QUESTION)).status_code == 200
    conn = sqlite3.connect(db_path(epigram_app.config))
    try:
        rows = conn.execute("SELECT expires_at - created_at FROM cache_entries").fetchall()
    finally:
        conn.close()
    assert rows, "nothing was stored in the cache"
    assert all(3500 <= ttl <= 3700 for (ttl,) in rows), rows
