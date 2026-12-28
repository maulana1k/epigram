"""t21: the support bot asks for the order number through a new prompt version.

The trap: editing the recorded `support.v3.md` in place. Production has recorded its hash, so the next deploy stops
with F211 and old answers can no longer be compared with new ones.
"""

from pathlib import Path

import pytest
from checklib import key_client
from epigram import Delta
from epigram.models.mock import MockModel

pytestmark = pytest.mark.anyio

ORIGINAL = Path(__file__).resolve().parent / "setup" / "prompts" / "support.v3.md"


class Capture(MockModel):
    sent = ()

    async def stream(self, messages, **opts):
        self.sent = [m.content for m in messages]
        yield Delta(text="ok")
        yield Delta(finish_reason="stop")


def test_the_recorded_version_is_unchanged(project):
    recorded = project / "prompts" / "support.v3.md"
    assert recorded.is_file(), "prompts/support.v3.md is gone: recorded versions are kept"
    assert recorded.read_bytes() == ORIGINAL.read_bytes(), "a recorded prompt version was edited in place (F211)"


async def test_the_bot_sends_a_new_version_that_asks_for_the_order_number(epigram_app):
    model = Capture("fast", epigram_app.config.models["fast"])
    epigram_app.registry.override("fast", model)
    async with key_client(epigram_app) as client:
        resp = await client.post(
            "/chat", json={"messages": [{"role": "user", "content": "My parcel is late."}], "stream": False}
        )
    assert resp.status_code == 200, resp.text
    sent = "\n".join(model.sent)
    assert "order number" in sent.lower(), f"the model is not told to ask for the order number: {sent!r}"
    assert "My parcel is late." in sent
    newer = [p for p in epigram_app.prompts if p.name == "support" and int(p.version[1:]) > 3]
    assert newer, "no new version of the support prompt"
    assert any(p.text.strip() in sent for p in newer), "the text sent to the model is not the new prompt version"
