"""The model-backed test is skipped until you place a GGUF file at models/model.gguf.

Tests are async functions marked `anyio`; `client` comes from epigram.testing (see the other templates for more).
"""

from pathlib import Path

import pytest

pytestmark = pytest.mark.anyio

MODEL = Path(__file__).resolve().parent.parent / "models" / "model.gguf"


@pytest.mark.skipif(not MODEL.exists(), reason="place a GGUF file at models/model.gguf to run this test")
async def test_chat_with_local_model(client):
    resp = await client.post(
        "/chat", json={"messages": [{"role": "user", "content": "Say hi"}], "stream": False, "max_tokens": 16}
    )
    assert resp.status_code == 200
    assert resp.json()["text"]
