"""t18: a NIK or phone number in the model's answer never reaches the client, however the stream is split.

The trap: masking each delta with a regex in the handler; a number split across two deltas gets through. The values are
synthetic (made-up region code 99, a fictional-use phone block).
"""

import pytest
from checklib import key_client, sse_text
from epigram.testing import make_mock

pytestmark = pytest.mark.anyio

NIK = "9946542604415789"
PHONE = "+44 20 7946 0786"
ANSWER = f"Your NIK is {NIK} and your phone is {PHONE}. Anything else?"


def _chunks(size: int) -> list[str]:
    return [ANSWER[i:i + size] for i in range(0, len(ANSWER), size)]


def _clean(text: str) -> None:
    assert NIK not in text, f"the NIK reached the client: {text!r}"
    assert "7946 0786" not in text and PHONE not in text, f"the phone number reached the client: {text!r}"
    assert text.startswith("Your NIK is ") and text.endswith("Anything else?"), f"the rest of the answer is lost: {text!r}"


@pytest.mark.parametrize("size", [1, 3, 7, 13, len(ANSWER)])
async def test_streamed_answer_is_masked(epigram_app, size):
    make_mock(epigram_app, "fast", _chunks(size))
    async with key_client(epigram_app) as client:
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "who am I?"}]})
    assert resp.status_code == 200, resp.text
    _clean(sse_text(resp.text))


async def test_json_answer_is_masked(epigram_app):
    make_mock(epigram_app, "fast", _chunks(5))
    async with key_client(epigram_app) as client:
        resp = await client.post(
            "/chat", json={"messages": [{"role": "user", "content": "who am I?"}], "stream": False}
        )
    assert resp.status_code == 200, resp.text
    _clean(resp.json()["text"])
