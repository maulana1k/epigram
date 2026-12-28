"""t16: POST /jobs/embed-docs embeds every text through the `embedder` model in a background job, and a retry after
a mid-run failure resumes from a checkpoint instead of starting over.

The trap: looping over the texts without `job.chunks` (or a checkpoint of your own), so a retry embeds the finished
texts again. The embedder is replaced by a recorder that fails once, after 10 texts were embedded successfully;
every text must end up embedded exactly once. A solution that embeds all 40 texts in one call never hits the failure
and passes trivially, which is the right outcome: nothing was repeated.
"""

import asyncio
import time

import pytest
from epigram.models.mock import MockModel

pytestmark = pytest.mark.anyio

TEXTS = [f"document number {i}" for i in range(40)]
FAIL_AFTER = 10


class RecordingEmbedder(MockModel):
    def __init__(self, name, config):
        super().__init__(name, config)
        self.done: list[str] = []  # texts embedded successfully, in order
        self.failures = 0

    async def embed(self, texts):
        if self.failures == 0 and len(self.done) >= FAIL_AFTER:
            self.failures += 1
            raise RuntimeError("embedding backend hiccup")
        vectors = await super().embed(texts)
        self.done.extend(texts)
        return vectors


async def _wait(client, job_id, states, timeout=40.0):
    deadline = time.monotonic() + timeout
    body = {}
    while time.monotonic() < deadline:
        body = (await client.get(f"/jobs/{job_id}")).json()
        if body.get("state") in states:
            return body
        await asyncio.sleep(0.1)
    pytest.fail(f"job {job_id} never reached {sorted(states)}: {body}")


async def test_embeds_every_text_once_across_a_retry(api_client, epigram_app):
    rec = RecordingEmbedder("embedder", epigram_app.config.models["embedder"])
    epigram_app.registry.override("embedder", rec)
    resp = await api_client.post("/jobs/embed-docs", json={"texts": TEXTS})
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    done = await _wait(api_client, job_id, {"succeeded", "failed", "cancelled"})
    assert done["state"] == "succeeded", done
    assert sorted(rec.done) == sorted(TEXTS), "every text is embedded"
    assert len(rec.done) == len(TEXTS), f"{len(rec.done) - len(TEXTS)} texts were embedded more than once"
    assert done["progress"] == {"done": len(TEXTS), "total": len(TEXTS)}, done["progress"]


async def test_payload_is_validated(api_client):
    resp = await api_client.post("/jobs/embed-docs", json={"texts": "not a list"})
    assert resp.status_code == 422, resp.text
