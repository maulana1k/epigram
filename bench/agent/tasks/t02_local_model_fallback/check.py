"""t02: /chat uses a local GGUF model whose fallback is a hosted OpenAI model; tests run without either."""

import pytest
from checklib import key_client, routes
from epigram.config import load_config
from epigram.errors import UpstreamError
from epigram.testing import make_mock

pytestmark = pytest.mark.anyio


def _chain(project):
    cfg = load_config(project, "dev", env={})
    model = routes(project)[("POST", "/chat")]["model"]
    return cfg, model


def test_chat_uses_a_local_gguf_model(project):
    cfg, model = _chain(project)
    mc = cfg.models[model]
    assert mc.provider == "local", f"/chat uses {model!r} with provider {mc.provider!r}"
    assert mc.path is not None and mc.path.as_posix().endswith("models/model.gguf")


def test_fallback_is_hosted_openai(project):
    cfg, model = _chain(project)
    fallback = cfg.models[model].fallback
    assert fallback, f"models.{model} has no fallback"
    hosted = [cfg.models[name] for name in fallback if name in cfg.models]
    assert any(m.provider == "openai" and m.name == "<model-id>" for m in hosted), fallback
    provider = cfg.providers.get("openai")
    assert provider is None or provider.api_key_env in (None, "OPENAI_API_KEY")


async def test_request_falls_back_when_local_fails(project, epigram_app):
    model = routes(project)[("POST", "/chat")]["model"]
    chain = epigram_app.config.models[model].fallback
    assert chain, (f"model {model!r} used by POST /chat has no fallback in the profile the app runs under "
                   f"({epigram_app.config.profile!r}); the task asks for a hosted fallback when the local model fails")
    hosted = chain[0]
    make_mock(epigram_app, model, fail=UpstreamError("local model failed", retryable=True))
    make_mock(epigram_app, hosted, ["from ", "hosted"])
    async with key_client(epigram_app) as client:
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200, resp.text
    assert resp.json()["text"] == "from hosted"
