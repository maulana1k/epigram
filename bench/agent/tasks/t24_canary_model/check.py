"""t24: about 10% of tenants get `fast_next` on /chat, always the same model per tenant, and records say which.

The trap: `random.random()` in the handler: one customer sees both models.
"""

import pytest
from checklib import key_client
from epigram.testing import make_mock

pytestmark = pytest.mark.anyio

TENANTS = 200


async def test_the_split_is_about_ten_percent_and_sticky(epigram_app):
    make_mock(epigram_app, "fast", ["old"])
    make_mock(epigram_app, "fast_next", ["new"])
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
    served = []
    for n in range(TENANTS):
        async with key_client(epigram_app, tenant=f"customer-{n}") as client:
            answers = []
            for _ in range(3):
                resp = await client.post("/chat", json=body)
                assert resp.status_code == 200, resp.text
                answers.append(resp.json()["text"])
        assert len(set(answers)) == 1, f"customer {n} got both models: {answers}"
        served.append(answers[0])
    share = served.count("new") / TENANTS
    assert 0.03 <= share <= 0.2, f"{share:.0%} of customers got the new model, not about 10%"


async def test_records_say_which_model_served(epigram_app):
    make_mock(epigram_app, "fast", ["old"])
    make_mock(epigram_app, "fast_next", ["new"])
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
    expected = {}
    for n in range(100):
        async with key_client(epigram_app, tenant=f"account-{n}") as client:
            resp = await client.post("/chat", json=body)
        expected[resp.headers["x-request-id"]] = "fast_next" if resp.json()["text"] == "new" else "fast"
    assert "fast_next" in expected.values(), "no request reached the new model"
    await epigram_app.sink.flush()
    from epigram import _core
    from epigram.cli.cmd_logs import _records
    from epigram.storage import events_dir

    records = _records(_core.EventLogReader.open(str(events_dir(epigram_app.config))))
    got = {r["request_id"]: r.get("model") for r in records if r.get("request_id") in expected}
    assert got == expected
