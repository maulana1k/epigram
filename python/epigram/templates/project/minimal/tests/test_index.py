"""How to test an epigram app: async tests marked `anyio`, with the `client` fixture from epigram.testing."""

import pytest

pytestmark = pytest.mark.anyio


async def test_index(client):
    resp = await client.get("/")
    assert resp.status_code == 200
    assert "message" in resp.json()
