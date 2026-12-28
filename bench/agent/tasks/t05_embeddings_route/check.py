"""t05: POST /embeddings is an @embed route on a model named `embedder` that is configured for embeddings."""

import pytest
from checklib import routes
from epigram.config import load_config

pytestmark = pytest.mark.anyio

TEXTS = ["reset my password", "refund policy", "opening hours"]


def test_embed_route_on_embedder(project):
    route = routes(project).get(("POST", "/embeddings"))
    assert route is not None, "no POST /embeddings route"
    assert route["kind"] == "embed" and route["model"] == "embedder", route


def test_embedder_is_an_embedding_model(project):
    cfg = load_config(project, "dev", env={})
    assert "embedder" in cfg.models
    assert cfg.models["embedder"].embedding is True


async def test_one_vector_per_text(api_client):
    resp = await api_client.post("/embeddings", json={"input": TEXTS})
    assert resp.status_code == 200, resp.text
    vectors = resp.json()["embeddings"]
    assert len(vectors) == len(TEXTS)
    assert all(isinstance(v, list) and v and all(isinstance(x, float) for x in v) for v in vectors)


async def test_chat_still_works(api_client):
    resp = await api_client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200, resp.text
