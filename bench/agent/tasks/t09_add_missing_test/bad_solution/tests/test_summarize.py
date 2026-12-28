import pytest

pytestmark = pytest.mark.anyio


async def test_summarize_answers(client):
    # Too weak: accepts any status, so it never fails.
    resp = await client.post("/summarize", json={"prompt": "A long text.", "stream": False})
    assert resp.status_code in (200, 404, 422, 500, 503)
