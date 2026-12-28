"""t19: POST /answer returns a typed `Answer` from the local model, and nothing that does not match it.

The model is a mock that keeps the local model's config, so epigram treats it as the local engine. The trap: asking for
JSON in the prompt and parsing the text by hand: the engine is not constrained (no grammar), and an invalid answer
becomes a 500 or reaches the client.
"""

import json

import pytest
from checklib import key_client
from epigram import Delta
from epigram.models.mock import MockModel

pytestmark = pytest.mark.anyio

VALID = '{"answer": "Nine to five", "confidence": "high"}'
INVALID = [
    '{"answer": "Nine to five", "confidence": "certain"}',
    '{"answer": "Nine to five"}',
    'Sure! Here is the JSON you asked for: {"answer": "Nine',
]
BODY = {"prompt": "When are you open?", "stream": False}


class Recording(MockModel):
    def __init__(self, name, config, text):
        super().__init__(name, config, script=[Delta(text=text), Delta(finish_reason="stop")])
        self.opts: list[dict] = []

    async def stream(self, messages, **opts):
        self.opts.append(opts)
        async for delta in super().stream(messages, **opts):
            yield delta


def _install(epigram_app, text: str) -> list[Recording]:
    local = [n for n, c in epigram_app.config.models.items() if c.provider in ("local", "mock") and not c.embedding]
    models = [Recording(n, epigram_app.config.models[n], text) for n in local]
    for m in models:
        epigram_app.registry.override(m.name, m)
    return models


def _answer(body: dict) -> dict:
    if "answer" in body:
        return body
    return body.get("output") or json.loads(body["text"])


async def _post(epigram_app):
    async with key_client(epigram_app) as client:
        return await client.post("/answer", json=BODY)


async def test_a_valid_answer_is_returned_typed(epigram_app):
    _install(epigram_app, VALID)
    resp = await _post(epigram_app)
    assert resp.status_code == 200, resp.text
    assert _answer(resp.json()) == {"answer": "Nine to five", "confidence": "high"}


def test_the_route_uses_the_local_model(project):
    from epigram.config import load_config

    cfg = load_config(project, "dev", env={})
    assert any(m.provider == "local" for m in cfg.models.values()), "no local model is configured"


async def test_the_local_engine_is_constrained(epigram_app):
    models = _install(epigram_app, VALID)
    resp = await _post(epigram_app)
    assert resp.status_code == 200, resp.text
    calls = [o for m in models for o in m.opts]
    assert calls and all(o.get("grammar") for o in calls), "the local model was called without a schema grammar"


@pytest.mark.parametrize("text", INVALID)
async def test_an_invalid_answer_never_reaches_the_client(epigram_app, text):
    _install(epigram_app, text)
    resp = await _post(epigram_app)
    assert 400 <= resp.status_code < 600 and resp.status_code != 500, (resp.status_code, resp.text)
    assert "Nine" not in resp.text, "the invalid answer was passed on"
