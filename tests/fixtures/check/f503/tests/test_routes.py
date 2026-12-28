import pytest
from app.routes import good_imported

pytestmark = pytest.mark.anyio


async def test_good(client):
    resp = await client.post("/good", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 200


async def test_summary(client):
    resp = await client.post("/orders/42/good_summary", json={"messages": []})
    assert resp.status_code == 200


def test_imported():
    assert good_imported.post
