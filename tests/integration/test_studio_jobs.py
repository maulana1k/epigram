"""The Jobs page of epigram Studio (decision A51): what its API answers over real SQLite, with a real worker."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from epigram import studio
from epigram.runtime.auth import create_key
from test_dev_recorder import JOBS, MAIL, dev, go, project
from test_studio_inspect import API, CHANGE, get, kinds, of, pick


async def post(d, path, status=200):
    r = await d.client.post(API + path, headers=CHANGE)
    assert r.status_code == status, r.text
    return r.json()


async def ended(d, job_id):
    for _ in range(500):
        job = await get(d, f"/jobs/{job_id}")
        if job["state"] in ("succeeded", "failed", "cancelled"):
            return job
        await asyncio.sleep(0.02)
    raise AssertionError("the job did not end")


def test_a_job_shows_its_error_and_never_its_payload(tmp_path):
    async def main():
        files = {"app/jobs/work.py": JOBS["app/jobs/work.py"].replace("if job.attempt == 1", "if True").replace("retries=1", "retries=0")}
        async with dev(project(tmp_path, files, '\n[storage]\nlog_prompts = "full"\n')) as d:
            r = await d.client.post("/jobs/work", json={"text": "a private payload"})
            job = await ended(d, r.json()["job_id"])
            assert (job["state"], job["attempt"], job["retries"], job["defined"], job["key_revoked"]) == ("failed", 1, 0, True, False)
            assert job["payload"] == {"bytes": len(b'{"text":"a private payload"}'), "fields": ["text"], "other_fields": 0, "items": None}
            assert job["at"]["file"] == "app/jobs/work.py" and job["at"]["line"] == job_line(files, "raise RuntimeError")
            assert "payload_sha" not in job and "checkpoint" not in job and "key_id" not in job
            assert (await get(d, "/errors"))["errors"][0]["fingerprint"] == job["at"]["fingerprint"]

            t = await get(d, "/requests/" + job["job_id"])
            assert t["about"]["kind"] == "job" and t["started_by"]["id"] == r.headers["x-request-id"]
            assert {"log", "model", "error"} <= set(kinds(t))
            start = await of(d, r)  # the request that submitted it has no event record, and still opens
            assert start["record"] is None and pick(start, "started")[0]["id"] == job["job_id"]

            listed = await get(d, "/jobs", state="failed")
            assert [j["job_id"] for j in listed["jobs"]] == [job["job_id"]] and listed["counts"]["failed"] == 1
            assert listed["worker"]["running"] and listed["lost"] == []
            [spec] = listed["defined"]
            assert (spec["name"], spec["file"], spec["retries"]) == ("work", "app/jobs/work.py", 0) and spec["line"]
            assert spec["schema"]["properties"]["text"]["type"] == "string"
            assert (await get(d, "/jobs", state="queued"))["jobs"] == [] and (await get(d, "/jobs", name="other"))["jobs"] == []
            await get(d, "/jobs", 422, state="odd")
            await get(d, "/jobs/nothing", 404)

    go(main())


def test_the_model_calls_of_a_job_count(tmp_path):
    async def main():
        async with dev(project(tmp_path, {"app/jobs/work.py": JOBS["app/jobs/work.py"]})) as d:
            r = await d.client.post("/jobs/work", json={"text": "hello"})
            await ended(d, r.json()["job_id"])
            [m] = [m for m in (await get(d, "/perf"))["models"] if m["tokens_out"]]
            assert m["latency"]["count"] == m["outcomes"]["ok"] >= 1 and m["latency"]["p50_ms"]

    go(main())


def job_line(files, text):
    return next(n for n, line in enumerate(files["app/jobs/work.py"].splitlines(), 1) if text in line)


def test_field_names_that_the_code_does_not_name_are_only_counted(tmp_path):
    async def main():
        files = {"app/jobs/work.py": "from epigram import Job, job\n\n\n@job(\"work\")\nasync def work(job: Job, req: dict) -> None:\n    pass\n"}
        async with dev(project(tmp_path, files)) as d:
            r = await d.client.post("/jobs/work", json={MAIL: 1, "x": 2})
            job = await ended(d, r.json()["job_id"])
            assert job["payload"]["fields"] == [] and job["payload"]["other_fields"] == 2 and MAIL not in json.dumps(job)

    go(main())


def test_run_a_job_again_and_cancel_one(tmp_path):
    async def main():
        async with dev(project(tmp_path, JOBS)) as d:
            first = (await d.client.post("/jobs/work", json={"text": "x"})).json()["job_id"]
            assert (await ended(d, first))["state"] == "succeeded"
            assert (await d.client.post(f"{API}/jobs/{first}/again")).status_code != 202  # a change needs the header
            new = await post(d, f"/jobs/{first}/again", 202)
            assert new["job_id"] != first and (await ended(d, new["job_id"]))["payload"] == (await get(d, f"/jobs/{first}"))["payload"]

            # A job that no code defines waits forever: it is named, cannot be repeated while it waits, and can be cancelled.
            await d.app.store.run(lambda conn: conn.execute("UPDATE jobs SET name = 'gone', state = 'queued' WHERE id = ?", (first,)))
            listed = await get(d, "/jobs", state="queued")
            assert listed["lost"] == ["gone"] and listed["jobs"][0]["defined"] is False
            await post(d, f"/jobs/{first}/again", 404)
            assert (await post(d, f"/jobs/{first}/cancel"))["state"] == "cancelled"
            assert (await get(d, "/jobs"))["lost"] == []
            await post(d, "/jobs/nothing/cancel", 404)
            await post(d, "/jobs/nothing/again", 404)

    go(main())


def test_a_job_of_a_revoked_key_or_with_an_old_payload_does_not_run_again(tmp_path):
    async def main():
        async with dev(project(tmp_path, JOBS)) as d:
            raw, record = await create_key(d.app.store, "dev", "api")
            r = await d.client.post("/jobs/work", json={"text": "x"}, headers={"Authorization": f"Bearer {raw}"})
            job_id = r.json()["job_id"]
            await ended(d, job_id)
            await d.app.store.run(lambda conn: conn.execute("UPDATE jobs SET payload = ? WHERE id = ?", (b'{"was": "secret words"}', job_id)))
            r = await d.client.post(f"{API}/jobs/{job_id}/again", headers=CHANGE)
            assert r.status_code == 422 and "payload type" in r.json()["error"]["message"] and "secret words" not in r.text
            await d.app.store.revoke_key(record.id)
            assert (await get(d, f"/jobs/{job_id}"))["key_revoked"]
            r = await d.client.post(f"{API}/jobs/{job_id}/again", headers=CHANGE)
            assert r.status_code == 422 and "revoked" in r.json()["error"]["message"]

    go(main())


def test_an_app_without_jobs_has_no_worker(tmp_path):
    async def main():
        async with dev(project(tmp_path)) as d:
            found = await get(d, "/jobs")
            assert found["jobs"] == found["defined"] == [] and not found["worker"]["running"]

    go(main())


def test_a_change_to_a_job_needs_the_studio_header(tmp_path):
    async def main():
        async with dev(project(tmp_path, JOBS)) as d:
            job_id = (await d.client.post("/jobs/work", json={"text": "x"})).json()["job_id"]
            await ended(d, job_id)
            for path in ("again", "cancel"):
                assert (await d.client.post(f"{API}/jobs/{job_id}/{path}")).status_code == 403, path
            assert len((await get(d, "/jobs"))["jobs"]) == 1

    go(main())


def test_the_page_says_what_is_missing_and_asks_before_it_repeats_something():
    folder = Path(studio.__file__).parent
    jobs, overview = (folder / "pages/jobs.js").read_text(encoding="utf-8"), (folder / "pages/overview.js").read_text(encoding="utf-8")
    for text in ("No worker is running", "No code defines", "can happen a second time", "It can change data and cost money",
                 "The values of the payload are never shown"):
        assert text in jobs, text
    assert jobs.count("confirmDialog(") == 2 and "innerHTML" not in jobs  # one for Start one, one for Run again and Cancel
    assert 'linkTo("job", ' in overview and '"#/jobs"' in overview  # an error in a job leads to the job
