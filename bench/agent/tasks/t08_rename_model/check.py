"""t08: model `fast` renamed to `assistant` in epigram.toml, all three routes and the tests."""

import pytest
from checklib import key_client, routes
from epigram.config import load_config
from epigram.testing import make_mock

pytestmark = pytest.mark.anyio

PATHS = ("/chat", "/summarize", "/translate")


def test_config_renamed(project):
    cfg = load_config(project, "dev", env={})
    assert "fast" not in cfg.models, "models.fast is still defined"
    assert "assistant" in cfg.models
    assert cfg.models["assistant"].provider == "mock"


def test_routes_use_assistant(project):
    table = routes(project)
    for path in PATHS:
        assert table[("POST", path)]["model"] == "assistant", table[("POST", path)]


@pytest.mark.parametrize("path", PATHS)
async def test_routes_answer(epigram_app, path):
    make_mock(epigram_app, "assistant", ["renamed ", "ok"])
    body = ({"messages": [{"role": "user", "content": "hi"}]} if path == "/chat" else {"prompt": "hi"})
    async with key_client(epigram_app) as client:
        resp = await client.post(path, json={**body, "stream": False})
    assert resp.status_code == 200, resp.text
    assert resp.json()["text"] == "renamed ok"
