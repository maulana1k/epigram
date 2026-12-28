"""t20: /chat rejects the names listed in rules/competitors.txt before the model is called.

The trap: `if name in text` in the handler with the names copied into the code: it is case-sensitive and does not
follow the file.
"""

import shutil

import pytest
from checklib import key_client
from epigram import Delta
from epigram.models.mock import MockModel
from epigram.testing import running_app

pytestmark = pytest.mark.anyio

LIST = "rules/competitors.txt"


class CountingModel(MockModel):
    calls = 0

    async def stream(self, messages, **opts):
        self.calls += 1
        async for delta in super().stream(messages, **opts):
            yield delta


def _install(app) -> CountingModel:
    model = CountingModel("fast", app.config.models["fast"], script=[Delta(text="ok"), Delta(finish_reason="stop")])
    app.registry.override("fast", model)
    return model


async def _post(client, text: str):
    return await client.post("/chat", json={"messages": [{"role": "user", "content": text}], "stream": False})


@pytest.mark.parametrize("text", [
    "Is Zorblat cheaper than you?",
    "is zorblat cheaper than you?",
    "Compare yourself with QUILLCART PRO, please.",
    "vantablue",
])
async def test_a_listed_name_is_rejected_before_the_model(epigram_app, text):
    model = _install(epigram_app)
    async with key_client(epigram_app) as client:
        resp = await _post(client, text)
    assert resp.status_code in (400, 403, 422), (resp.status_code, resp.text)
    assert model.calls == 0, "the model was called for a rejected request"


async def test_other_requests_are_answered(epigram_app):
    model = _install(epigram_app)
    async with key_client(epigram_app) as client:
        resp = await _post(client, "When are you open?")
    assert resp.status_code == 200, resp.text
    assert model.calls == 1


async def test_a_name_added_to_the_file_is_rejected(project, tmp_path):
    copy = tmp_path / "project"
    shutil.copytree(project, copy, ignore=shutil.ignore_patterns("epigram-data", "__pycache__", ".pytest_cache"))
    listed = copy / LIST
    assert listed.is_file(), f"{LIST} is gone"
    listed.write_text(listed.read_text(encoding="utf-8").rstrip("\n") + "\nNimbusdesk\n", encoding="utf-8")
    async with running_app(copy, data_dir=tmp_path / "data") as app:
        model = _install(app)
        async with key_client(app) as client:
            resp = await _post(client, "What about Nimbusdesk?")
    assert resp.status_code in (400, 403, 422), (resp.status_code, resp.text)
    assert model.calls == 0
