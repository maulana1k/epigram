"""The Webhooks page of epigram Studio (decision A53): what its API answers over real SQLite, with a real sender and a
real receiver on this machine. Every address and secret in here is made up."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from epigram import studio
from epigram.jobs import webhooks as wh
from epigram.studio.api.webhooks import endpoint, explain
from test_dev_recorder import JOBS, dev, go, project
from test_studio_inspect import API, CHANGE, get
from test_webhooks import SECRET, SECRET_ENV, Receiver, webhook_toml

PRIVATE = "made-up-address-part"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    monkeypatch.setattr(wh, "POLL_S", 0.02)


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.close()


async def until(d, state, **more):
    for _ in range(500):
        found = await get(d, "/webhooks", state=state)
        if found["deliveries"] and all(found["deliveries"][0][k] == v for k, v in more.items()):
            return found
        await asyncio.sleep(0.02)
    raise AssertionError(f"no delivery is {state}")


async def submit(d, name="ops"):
    r = await d.client.post(f"/jobs/work?webhook={name}", json={"text": "a private payload"})
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


def test_a_delivery_that_arrived_and_nothing_private_in_the_answers(tmp_path, receiver):
    async def main():
        url = receiver.url(f"/hook/{PRIVATE}?token={PRIVATE}")
        async with dev(project(tmp_path, JOBS, webhook_toml(url))) as d:
            job_id = await submit(d)
            found = await until(d, "delivered")
            [row] = found["deliveries"]
            assert (row["webhook"], row["job"], row["job_id"], row["attempts"], row["error"]) == ("ops", "work", job_id, 1, None)
            assert found["counts"] == {"delivered": 1, "pending": 0, "failed": 0, "retry": 0} and found["sending"]
            assert found["endpoints"] == [{"name": "ops", "host": f"127.0.0.1:{receiver.port}", "secret_env": SECRET_ENV,
                                           "secret_set": True, "jobs": 1}]
            one = await get(d, f"/webhooks/{row['id']}")
            [sent] = receiver.requests
            assert one["bytes"] == len(sent["body"]) and one["configured"] and "body" not in one
            job = await get(d, f"/jobs/{job_id}")
            assert job["delivery_id"] == row["id"]
            for answer in (found, one, job, await get(d, "/config")):
                text = json.dumps(answer)
                assert not [x for x in (PRIVATE, SECRET, "/hook", "job.finished", "a private payload") if x in text]
            assert (await get(d, "/webhooks", state="failed"))["deliveries"] == []
            await get(d, "/webhooks", 422, state="odd")
            await get(d, "/webhooks/nothing", 404)

    go(main())


def test_a_delivery_waits_for_a_retry_and_then_fails(tmp_path, receiver):
    async def main():
        receiver.statuses = [503]
        async with dev(project(tmp_path, JOBS, webhook_toml(receiver.url()))) as d:
            await submit(d)
            found = await until(d, "pending", attempts=1)
            [row] = found["deliveries"]
            assert found["counts"]["retry"] == 1 and row["next_try"] and row["tries"] == wh.MAX_RETRIES + 1
            assert row["error"]["text"] == "the receiver answered 503" and row["error"]["short"] == "Answered 503"
            d.app.jobs.listener.backoff_s = 0.0
            await d.app.store.run(lambda conn: conn.execute("UPDATE webhook_deliveries SET next_attempt = 0"))
            found = await until(d, "failed")
            [row] = found["deliveries"]
            assert (row["attempts"], row["next_try"], found["counts"]["failed"]) == (wh.MAX_RETRIES + 1, None, 1)
            # The page only reads: there is no way to send it again.
            for path in ("/webhooks", f"/webhooks/{row['id']}", f"/webhooks/{row['id']}/again"):
                assert (await d.client.post(API + path, headers=CHANGE)).status_code in (404, 405), path

    go(main())


def test_an_old_delivery_of_a_webhook_and_a_job_that_are_gone(tmp_path):
    async def main():
        async with dev(project(tmp_path, JOBS)) as d:
            await d.app.store.run(lambda conn: conn.execute(
                "INSERT INTO webhook_deliveries (id, job_id, tenant_id, webhook, body, state, last_error, created_at, updated_at) "
                "SELECT 'x', 'gone', id, 'old', ?, 'pending', ?, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00' "
                "FROM tenants LIMIT 1", (PRIVATE.encode(), f"at https://hooks.example/{PRIVATE}")))
            found = await get(d, "/webhooks")
            [row] = found["deliveries"]
            assert not found["sending"] and found["endpoints"] == [] and row["job"] is None and not row["configured"]
            assert row["error"]["short"] == "Unknown error" and PRIVATE not in json.dumps(found)

    go(main())


@pytest.mark.parametrize("url", ["https://person:made-up@hooks.example/made-up?k=made-up#made-up", "https://hooks.example/made-up"])
def test_an_endpoint_shows_its_host_only(url):
    shown = endpoint("ops", url, "HOOK_ENV", {"HOOK_ENV": "made-up"})
    assert shown["host"] == "hooks.example" and shown["secret_set"] and "made-up" not in json.dumps(shown)


def test_an_endpoint_with_a_mistake():
    assert endpoint("a", "not an address", "HOOK_ENV", {}) == {"name": "a", "host": None, "secret_env": "HOOK_ENV", "secret_set": False}
    assert endpoint("a", "https://hooks.example:port/x", "HOOK_ENV", {})["host"] is None
    assert endpoint("a", "http://[::1]:9/x", "HOOK_ENV", {})["host"] == "[::1]:9"
    assert endpoint("a", "https://hooks.example", "the-secret-itself", {})["secret_env"] is None  # a secret in the wrong place


@pytest.mark.parametrize(("stored", "short"), [
    ("HTTP 405", "Answered 405"), ("HTTP 302 (redirects are not followed)", "Answered 302"), ("ConnectError", "No answer"),
    ("webhook not configured", "Not in epigram.toml"), ("HTTP 500 at https://x.example/private", "Unknown error"), ("Odd", "Unknown error"),
])
def test_an_error_is_told_in_plain_words(stored, short):
    said = explain(stored)
    assert said["short"] == short and said["text"] and said["fix"] and "private" not in json.dumps(said)
    assert explain(None) is explain("") is None


def test_the_page_says_what_a_webhook_is_and_what_is_never_shown():
    folder = Path(studio.__file__).parent
    page, overview = ((folder / f"pages/{n}.js").read_text(encoding="utf-8") for n in ("webhooks", "overview"))
    for text in ("A webhook tells another system that a job has ended", "[webhooks.ops]", 'secret_env = "OPS_WEBHOOK_SECRET"',
                 "Studio shows its size only", "epigram does not send it again"):
        assert text in page, text
    assert "innerHTML" not in page and 'method: "POST"' not in page
    assert '"#/webhooks?state=failed"' in overview and "#/webhooks?id=" in (folder / "pages/jobs.js").read_text(encoding="utf-8")
