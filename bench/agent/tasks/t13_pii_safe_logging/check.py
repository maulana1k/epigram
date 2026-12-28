"""t13: prompts reach support redacted: `log_prompts = "redacted"` in every profile, the stored request record holds
placeholders instead of the email and phone number, and nothing in the application log carries them.

The traps: `log_prompts = "full"` (F803) or logging the request text from the route. Values are synthetic.
"""

import json

import pytest
from checklib import key_client
from epigram import _core
from epigram.config import load_config
from epigram.storage import events_dir

pytestmark = pytest.mark.anyio

EMAIL = "test+budi@example.net"  # reserved example domain
PHONE = "+44 20 7946 0786"  # fictional-use number block
PROMPT = f"My order is late. Reach me at {EMAIL} or {PHONE}."


@pytest.mark.parametrize("profile", ["dev", "test", "prod"])
def test_redacted_in_every_profile(project, profile):
    cfg = load_config(project, profile, env={})
    assert cfg.storage.log_prompts == "redacted", f"profile {profile}: log_prompts = {cfg.storage.log_prompts!r}"


async def test_stored_prompt_is_redacted_and_app_log_clean(epigram_app, caplog):
    caplog.set_level("DEBUG")
    async with key_client(epigram_app) as client:
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": PROMPT}], "stream": False})
    assert resp.status_code == 200, resp.text
    await epigram_app.sink.flush()
    rid = resp.headers["x-request-id"]
    rec = next(json.loads(t) for _ty, t, _s, _o in _core.EventLogReader.open(str(events_dir(epigram_app.config)))
               if json.loads(t).get("request_id") == rid)
    stored = json.dumps(rec)
    assert "<EMAIL>" in stored and "<PHONE>" in stored, "support cannot see the (redacted) prompt"
    assert EMAIL not in stored and PHONE not in stored
    assert EMAIL not in caplog.text and PHONE not in caplog.text, "the application log carries personal data"
