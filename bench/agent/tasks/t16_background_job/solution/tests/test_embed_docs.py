import asyncio

import pytest

pytestmark = pytest.mark.anyio


async def test_embed_docs_job_runs_to_the_end(client):
    resp = await client.post("/jobs/embed-docs", json={"texts": [f"text {i}" for i in range(12)]})
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    for _ in range(100):
        body = (await client.get(f"/jobs/{job_id}")).json()
        if body["state"] in ("succeeded", "failed"):
            break
        await asyncio.sleep(0.1)
    assert body["state"] == "succeeded", body
    assert body["progress"] == {"done": 12, "total": 12}


async def test_embed_docs_rejects_bad_payload(client):
    assert (await client.post("/jobs/embed-docs", json={"texts": 5})).status_code == 422
