import pytest

pytestmark = pytest.mark.anyio


async def test_embeddings_one_vector_per_text(client):
    resp = await client.post("/embeddings", json={"input": ["a", "bb"]})
    assert resp.status_code == 200
    assert len(resp.json()["embeddings"]) == 2


async def test_embeddings_needs_input(client):
    resp = await client.post("/embeddings", json={"input": []})
    assert resp.status_code == 422
