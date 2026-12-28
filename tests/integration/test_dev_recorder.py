"""The dev recorder (decision A46) through the whole app: real SQLite, real event log, scripted models."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from _harness import BASE_TOML, chat_body, parse_sse, write_app
from epigram.app import create_app
from epigram.byok import Secret
from epigram.errors import UpstreamError
from epigram.models.toolcalls import ToolCall, ToolDelta
from epigram.runtime.auth import create_key
from epigram.testing import make_mock
from epigram.types import Delta, Message, Prediction, Usage

MAIL = "someone@example.com"

ROUTES = {
    "app/routes/chat.py": '''
import asyncio
import logging

from epigram import Chat, Context, HTTPError, chat, stream

log = logging.getLogger("shop")
TASKS = []


def in_thread():
    log.warning("from a thread")


async def later():
    await asyncio.sleep(0.05)
    log.warning("after the answer")


@chat(model="fast", temperature=0.2)
async def post(req: Chat, ctx: Context) -> stream[str]:
    said = req.last_user_text
    log.warning("asked: %s", said)
    if said == "tasks":
        await asyncio.gather(asyncio.create_task(asyncio.sleep(0)), asyncio.to_thread(in_thread))
        TASKS.append(asyncio.create_task(later()))
    if said.startswith("crash"):
        raise RuntimeError(f"cannot serve {said}")
    if said == "swallow":
        try:
            1 / 0
        except ZeroDivisionError:
            log.exception("it went wrong")
    if said == "teapot":
        raise HTTPError(418, "teapot", "short and stout")
    return ctx.model.stream(req.messages, system="Be kind.")
''',
}


class Dev:
    def __init__(self, app, client):
        self.app, self.client, self.rec = app, client, app.recorder

    async def say(self, text="hi", path="/chat", **extra):
        return await self.client.post(path, json=chat_body(text, **extra))

    async def timeline(self, id):
        await self.app.sink.flush()
        return await asyncio.to_thread(self.rec.timeline, id)

    async def events(self, response, kind=None):
        found = (await self.timeline(response.headers["x-request-id"]))["events"]
        return [e for e in found if kind is None or e["kind"] == kind]

    def raw(self):
        """Every byte the recorder has on disk."""
        self.rec.flush()
        return b"".join(p.read_bytes() for p in self.rec.path.parent.glob("dev-recorder.db*"))


@asynccontextmanager
async def dev(root, mocks=None):
    app = create_app(str(root), "dev")
    app.print_dev_key = False
    app.asgi()
    await app.startup()
    try:
        for name, kw in (mocks or {}).items():
            make_mock(app, name, **kw)
        transport = httpx.ASGITransport(app=app.asgi())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost",
                                     headers={"Authorization": f"Bearer {app.dev_key}"}) as client:
            yield Dev(app, client)
    finally:
        await app.shutdown()


def project(tmp_path, files=ROUTES, toml=""):
    return write_app(tmp_path / "proj", BASE_TOML + toml, files)


def go(coro):
    asyncio.run(coro)


@pytest.mark.parametrize("stream", [True, False])
def test_a_request_shows_the_final_prompt_the_answer_and_its_log_lines(tmp_path, stream):
    async def main():
        async with dev(project(tmp_path)) as d:
            r = await d.say(f"mail {MAIL}", stream=stream, max_tokens=50)
            assert r.status_code == 200
            [call] = await d.events(r, "model")
            assert call["messages"] == [{"role": "system", "content": "Be kind."}, {"role": "user", "content": "mail <EMAIL>"}]
            assert call["options"] == {"max_tokens": 50, "temperature": 0.2}
            assert (call["model"], call["provider"], call["attempt"], call["reason"]) == ("fast", "mock", 1, "first")
            assert (call["answer"], call["finish_reason"], call["outcome"]) == ("Hello from mock", "stop", "ok")
            assert call["tokens_in"] > 0 and call["tokens_out"] == 3 and call["cost_usd"] > 0 and call["dur_ms"] > 0
            assert call["ttft_ms"] is not None if stream else True
            assert (call["text"], call["cut"], call["route"]) == ("redacted", False, "/chat")
            [line] = await d.events(r, "log")
            assert (line["level"], line["logger"], line["message"]) == ("WARNING", "shop", "asked: mail <EMAIL>")
            assert line["file"] == "app/routes/chat.py"
            names = [e["name"] for e in await d.events(r, "span")]
            assert "epigram.handler" in names and "epigram.model" not in names  # the recorded call shows it better
            [record] = (await d.timeline(r.headers["x-request-id"]))["records"]
            assert record["cost_usd"] == call["cost_usd"]
            assert MAIL.encode() not in d.raw()
            assert oct(d.rec.path.stat().st_mode & 0o777) == "0o600"

    go(main())


@pytest.mark.parametrize("mode", ["off", "redacted", "full"])
def test_text_follows_log_prompts(tmp_path, mode):
    async def main():
        async with dev(project(tmp_path, toml=f'\n[storage]\nlog_prompts = "{mode}"\n')) as d:
            await d.say(f"mail {MAIL}")
            r = await d.say(f"crash {MAIL}")
            assert r.status_code == 500
            [error] = d.rec.list_errors()
            [call] = d.rec.list_model_calls()
            line = d.rec.list_logs(logger="shop")[-1]
            shown = {"off": None, "redacted": "<EMAIL>", "full": MAIL}[mode]
            assert error["message"] == (shown and f"cannot serve crash {shown}")
            assert call["messages"][1] == {"role": "user", "content": shown and f"mail {shown}"}
            assert call["answer"] == (shown and "Hello from mock")
            assert line["message"] == (shown and f"asked: mail {shown}")
            assert error["type"] == "RuntimeError" and error["function"] == "post" and call["tokens_out"] == 3
            assert (MAIL.encode() in d.raw()) is (mode == "full")
            if mode == "off":
                assert b"Hello from mock" not in d.raw() and b"Be kind" not in d.raw().replace(b'system=\\"Be kind.', b"")

    go(main())


def test_secrets_are_hidden_in_every_mode(tmp_path, monkeypatch):
    app_key, tenant_key, token = (f"{name}-{os.urandom(12).hex()}" for name in ("plain", "tenant", "opaque"))
    monkeypatch.setenv("SHOP_API_KEY", app_key)
    pattern = "sk-test-" + os.urandom(12).hex()

    async def main():
        async with dev(project(tmp_path, toml='\n[storage]\nlog_prompts = "full"\n')) as d:
            words = f"{app_key} {pattern} {d.app.dev_key} Authorization: Bearer {token} postgres://me:{token}@db/x"
            await d.say(words)
            assert (await d.say(f"crash {words}")).status_code == 500
            from epigram.models.registry import ResolvedModel

            async def stored_key(self, i):  # what resolve_key gives for a model with key_source = "tenant"
                return Secret(tenant_key), "tenant"

            monkeypatch.setattr(ResolvedModel, "_key", stored_key)
            for stream in (True, False):
                await d.say(f"with {tenant_key}", stream=stream)
            await d.say(f"later {tenant_key}")
            raw = d.raw()
            for secret in (app_key, tenant_key, token, pattern, d.app.dev_key):
                assert secret.encode() not in raw
            assert "<SECRET>" in d.rec.list_errors()[0]["message"]
            assert "<SECRET>" in d.rec.list_model_calls()[0]["messages"][1]["content"]

    go(main())


FLAGGED = {"app/routes/chat.py": ROUTES["app/routes/chat.py"].replace(
    "@chat(model", '@guard.input(blocklist=["forbidden"])\n@guard.output(blocklist=["badword"])\n@chat(model').replace(
    "chat, stream", "chat, guard, stream")}


@pytest.mark.parametrize("keep", [False, True])
def test_a_flagged_request_keeps_no_text(tmp_path, keep):
    toml = '\n[storage]\nlog_prompts = "full"\n' + ("\n[guard]\nlog_flagged_text = true\n" if keep else "")

    async def main():
        async with dev(project(tmp_path, FLAGGED, toml), {"fast": {"script": ["well ", "badword ", "there"]}}) as d:
            r = await d.say("tell me the zanzibar thing", stream=False)
            assert r.json().get("error", {}).get("code") == "guard_blocked"
            [call] = await d.events(r, "model")
            [line] = await d.events(r, "log")
            assert call["outcome"] in ("ok", "cancelled") and call["text"] == ("full" if keep else "flagged")
            assert (line["message"] is None) is not keep and (b"zanzibar" in d.raw()) is keep

    go(main())


UNCHECKED = '''
import asyncio

from epigram import Chat, Context, GuardResult, chat, guard, stream


async def slow(text: str, ctx: Context) -> GuardResult:
    await asyncio.sleep(30)
    return GuardResult.ok()


@guard.custom(slow, on="output")
@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
'''


def test_an_answer_whose_checks_did_not_end_is_not_kept(tmp_path):
    toml = '\n[storage]\nlog_prompts = "full"\n\n[policy]\nrequest_timeout_s = 0.3\n'

    async def main():
        async with dev(project(tmp_path, {"app/routes/ask.py": UNCHECKED}, toml), {"fast": {"script": ["zanzibar"]}}) as d:
            r = await d.say("a question", "/ask", stream=False)
            assert r.status_code == 504, r.text
            [call] = await d.events(r, "model")
            assert call["answer"] is None and call["messages"][-1]["content"] == "a question"
            assert b"zanzibar" not in d.raw()

    go(main())


UNCHECKED_PREDICT = '''
import asyncio

from pydantic import BaseModel

from epigram import Context, GuardResult, guard, predict


class Ticket(BaseModel):
    text: str


class Label(BaseModel):
    label: str


async def slow(text: str, ctx: Context) -> GuardResult:
    await asyncio.sleep(30 if text == "zanzibar" else 0)
    return GuardResult.ok()


@guard.custom(slow, on="output")
@predict(model="fast", input=Ticket, output=Label)
async def post(req: Ticket, ctx: Context) -> Label:
    return await ctx.model.predict(req)
'''


def test_a_prediction_whose_checks_did_not_end_is_not_kept(tmp_path):
    toml = '\n[storage]\nlog_prompts = "full"\n\n[policy]\nrequest_timeout_s = 0.3\n'

    async def main():
        async with dev(project(tmp_path, {"app/routes/label.py": UNCHECKED_PREDICT}, toml)) as d:
            model = make_mock(d.app, "fast")

            async def answer(label):
                async def predict(inputs, **opts):
                    return Prediction(output={"label": label}, usage=Usage(1, 1), model="fast", cost_usd=0.0)

                model.predict = predict
                r = await d.client.post("/label", json={"text": "a question"})
                [call] = await d.events(r, "model")
                return r.status_code, call["output"], call["input"]

            assert await answer("zanzibar") == (504, None, {"text": "a question"})
            assert b"zanzibar" not in d.raw()
            assert await answer("billing") == (200, {"label": "billing"}, {"text": "a question"})

    go(main())


def test_attempts_say_why_they_were_made(tmp_path):
    busy = UpstreamError(f"upstream returned HTTP 429: slow down {MAIL}", retryable=True)

    async def main():
        async with dev(project(tmp_path), {"fast": {"script": [], "fail": busy}}) as d:
            # a mock with a script appends a finish, so give it none
            d.app.registry._models["fast"].script = []
            r = await d.say()
            assert r.status_code == 200
            first, second = await d.events(r, "model")
            assert (first["model"], first["outcome"], first["status"], first["reason"]) == ("fast", "error", 429, "first")
            assert first["error"] == {"type": "UpstreamError", "message": "upstream returned HTTP 429: slow down <EMAIL>"}
            assert (second["model"], second["attempt"], second["reason"]) == ("backup", 2, "upstream_error")
            assert d.rec.list_errors() == []  # the request was answered

            d.app.registry._models["backup"].fail = busy
            d.app.registry._models["backup"].script = []
            assert (await d.say()).status_code == 503
            [error] = d.rec.list_errors()
            assert error["type"] == "epigram.errors.UpstreamError" and error["request_id"]

    go(main())


SCHEMA_ROUTE = '''
from pydantic import BaseModel

from epigram import Chat, Context, chat, guard, stream


class Answer(BaseModel):
    n: int


@guard.output(schema=Answer, on_fail="retry:1")
@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
'''


def test_a_schema_retry_is_a_call_of_its_own(tmp_path):
    async def main():
        async with dev(project(tmp_path, {"app/routes/ask.py": SCHEMA_ROUTE}), {"fast": {"script": ["not json"]}}) as d:
            r = await d.say(path="/ask", stream=False)
            assert r.status_code == 422
            first, again = await d.events(r, "model")
            assert (first["reason"], again["reason"]) == ("first", "schema_retry")
            assert again["messages"][-2] == {"role": "assistant", "content": "not json"}
            assert first["messages"][0]["role"] == "system"  # what epigram added to ask for the schema

    go(main())


def test_errors_are_grouped_and_show_the_developers_code(tmp_path):
    async def main():
        async with dev(project(tmp_path)) as d:
            for n in range(3):
                assert (await d.say(f"crash {n}")).status_code == 500
            swallowed = await d.say("swallow")
            assert swallowed.status_code == 200
            assert (await d.say("teapot")).status_code == 418  # an answer, not an error
            division, crash = d.rec.list_errors()
            assert (crash["count"], crash["message"], crash["where"]) == (3, "cannot serve crash 2", "POST /chat")
            full = d.rec.get_error(crash["fingerprint"])
            frame = full["frames"][full["own_frame"]]
            assert (frame["file"], frame["function"], frame["own"]) == ("app/routes/chat.py", "post", True)
            assert dict(map(tuple, frame["code"]))[frame["line"]].strip().startswith("raise RuntimeError")
            assert not full["frames"][0]["own"] and full["frames"][0]["file"].startswith("epigram/")
            assert len(full["occurrences"]) == 3
            assert d.rec.get_error(full["occurrences"][-1]["id"])["message"] == "cannot serve crash 0"
            assert (division["type"], division["where"], division["count"]) == ("ZeroDivisionError", "shop", 1)
            assert division["request_id"] == swallowed.headers["x-request-id"]
            assert "f_locals" not in json.dumps(full) and "locals" not in frame
            assert d.rec.get_error("nothing") is None

    go(main())


def test_tasks_and_threads_of_a_request_belong_to_it(tmp_path):
    async def main():
        async with dev(project(tmp_path)) as d:
            r, other = await asyncio.gather(d.say("tasks"), d.say("other"))
            await asyncio.sleep(0.1)
            assert [e["message"] for e in await d.events(r, "log")] == ["asked: tasks", "from a thread", "after the answer"]
            assert [e["message"] for e in await d.events(other, "log")] == ["asked: other"]
            import logging

            logging.getLogger("outside").warning("no request")
            [line] = d.rec.list_logs(logger="outside")
            assert line["request_id"] is None

    go(main())


RUN_FILES = {
    "app/routes/support.py": '''
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.run(req.messages, tools=["find_order", "refund_order"])
''',
    "app/tools/orders.py": '''
import logging

from epigram import tool

log = logging.getLogger("orders")


@tool(writes=False)
async def find_order(order_id: str) -> str:
    """Find an order."""
    raise LookupError(f"no order {order_id}")


@tool(writes=True)
async def refund_order(order_id: str) -> str:
    """Refund an order."""
    log.warning("refunding %s", order_id)
    return "refunded"
''',
}


def asks(name):
    return [ToolDelta(finish_reason="stop", usage=Usage(10, 5), calls=(ToolCall("m1", name, '{"order_id": "7"}'),))]


def script(app, turns):
    model = app.registry.get("fast")._models[0]

    async def stream(messages, **opts):
        for d in turns.pop(0):
            yield d

    model.stream = stream


ANSWER = [Delta(text="done"), Delta(finish_reason="stop", usage=Usage(20, 5))]


@pytest.mark.parametrize("restart", [False, True])
def test_a_run_that_goes_on_after_approval_belongs_to_its_request(tmp_path, restart):
    root = project(tmp_path, RUN_FILES)

    async def approve(d, run):
        raw, _ = await create_key(d.app.store, "dev", "approve")
        [call] = run["calls"]
        r = await d.client.post(f"/runs/{run['id']}/approve", json={"call_id": call["id"], "status": call["status"]},
                                headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 200, r.text
        for _ in range(200):
            if (await d.client.get(f"/runs/{run['id']}")).json()["state"] == "completed":
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the run did not end")

    async def check(d, request_id, run_id):
        t = await d.timeline(request_id)
        assert [(s["id"], s["kind"], s["started_by"]) for s in t["started"]] == [(run_id, "run", request_id)]
        calls = [e for e in t["events"] if e["kind"] == "model"]
        assert [c["request_id"] for c in calls] == [request_id, request_id, run_id]
        assert {c["run_id"] for c in calls} == {run_id}
        assert calls[0]["tools"] == ["find_order", "refund_order"]
        assert calls[0]["tool_calls"] == [{"id": "m1", "tool": "find_order", "arguments": '{"order_id": "7"}'}]
        assert calls[2]["messages"][-1]["results"][0]["id"] == "m1" and calls[2]["answer"] == "done"
        assert [e["message"] for e in t["events"] if e["kind"] == "log" and e["logger"] == "orders"] == ["refunding 7"]
        assert [e["attrs"]["tool"] for e in t["events"] if e.get("name") == "epigram.tool"] == ["find_order", "refund_order"]
        [error] = [e for e in t["events"] if e["kind"] == "error"]
        assert (error["type"], error["where"], error["function"]) == ("LookupError", "tool find_order", "find_order")
        assert [r["method"] for r in t["records"]] == ["POST", "RUN"]
        later = await d.timeline(run_id)
        assert later["started_by"] == request_id
        assert len([e for e in later["events"] if e["kind"] == "model"]) == 3

    async def main():
        async with dev(root) as d:
            script(d.app, [asks("find_order"), asks("refund_order"), ANSWER])
            r = await d.say("refund 7", "/support")
            run = parse_sse(r.text)[-1][1]["run"]
            assert run["state"] == "waiting_approval"
            if not restart:
                await approve(d, run)
                return await check(d, r.headers["x-request-id"], run["id"])
        async with dev(root) as d:
            script(d.app, [ANSWER])
            await approve(d, run)
            await check(d, r.headers["x-request-id"], run["id"])

    go(main())


JOBS = {"app/jobs/work.py": '''
import logging

from pydantic import BaseModel

from epigram import Job, Message, job

log = logging.getLogger("work")


class Items(BaseModel):
    text: str


@job("work", retries=1)
async def work(job: Job, req: Items) -> None:
    log.warning("attempt %d", job.attempt)
    await job.ctx.models["fast"].complete([Message(role="user", content=req.text)], temperature=0.0)
    if job.attempt == 1:
        raise RuntimeError(f"cannot reach {req.text}")
'''}


def test_a_job_belongs_to_the_request_that_started_it(tmp_path):
    async def main():
        async with dev(project(tmp_path, JOBS)) as d:
            r = await d.client.post("/jobs/work", json={"text": MAIL})
            job_id = r.json()["job_id"]
            for _ in range(500):
                if (await d.client.get(f"/jobs/{job_id}")).json()["state"] == "succeeded":
                    break
                await asyncio.sleep(0.02)
            t = await d.timeline(r.headers["x-request-id"])
            assert [(s["id"], s["kind"], s["name"]) for s in t["started"]] == [(job_id, "job", "work")]
            calls = [e for e in t["events"] if e["kind"] == "model"]
            assert len(calls) == 2 and {c["job_id"] for c in calls} == {job_id}
            assert calls[0]["cost_usd"] > 0 and calls[0]["options"]["temperature"] == 0.0
            [error] = [e for e in t["events"] if e["kind"] == "error"]
            assert (error["message"], error["where"], error["own_frame"]) == (
                "cannot reach <EMAIL>", "job work (attempt 1)", len(error["frames"]) - 1)
            assert [e["message"] for e in t["events"] if e.get("logger") == "work"] == ["attempt 1", "attempt 2"]
            assert (await d.timeline(job_id))["started_by"] == r.headers["x-request-id"]

    go(main())


CACHED = {"app/routes/ask.py": '''
from epigram import Chat, Context, cache, chat, stream


@cache(ttl="1h")
@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    if req.last_user_text == "crash":
        raise RuntimeError("no")
    return ctx.model.stream(req.messages)
'''}


def test_a_cache_miss_says_why(tmp_path):
    async def main():
        async with dev(project(tmp_path, CACHED)) as d:
            async def miss(text):
                r = await d.say(text, "/ask")
                return [(e["reason"], e["stored"], e["not_stored"]) for e in await d.events(r, "cache")]

            assert await miss("hi") == [("no_entry", True, None)]
            assert await miss("hi") == []  # a hit: the event record says so
            await d.app.store.run(lambda conn: conn.execute("UPDATE cache_entries SET expires_at = 1"))
            assert await miss("hi") == [("expired", True, None)]
            assert await miss("crash") == [("no_entry", False, "error")]

    go(main())


def test_an_error_of_a_startup_hook_is_there_after_the_restart(tmp_path):
    root = project(tmp_path)

    async def main():
        app = create_app(str(root), "dev")
        app.print_dev_key = False

        async def hook():
            raise ValueError("no database")

        app.on_startup(hook)
        with pytest.raises(ValueError):
            await app.startup()
        async with dev(root) as d:
            [error] = d.rec.list_errors()
            assert (error["type"], error["message"], error["where"], error["request_id"]) == (
                "ValueError", "no database", "startup", None)

    go(main())


def test_a_recorder_that_fails_never_breaks_a_request(tmp_path, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="epigram")  # a CLI command run in this process sets it to ERROR

    async def main():
        async with dev(project(tmp_path)) as d:
            def full(*args):
                raise sqlite3.OperationalError("database or disk is full")

            monkeypatch.setattr(d.rec.file, "write", full)
            assert (await d.say()).status_code == 200
            d.rec.flush()
            assert (await d.say()).status_code == 200
            assert d.rec.status()["stopped"] == "OperationalError" and d.rec.status()["dropped"] > 0
        async with dev(project(tmp_path)) as d:
            from epigram.observe import dev_recorder

            monkeypatch.setattr(dev_recorder.Scope, "add", lambda self, item: 1 / 0)
            assert (await d.say()).status_code == 200
            assert (await d.say("crash")).status_code == 500
            assert d.rec.stopped == "ZeroDivisionError"

    go(main())
    assert len([r for r in caplog.records if "the dev recorder stopped" in r.getMessage()]) == 2


def test_purge_deletes_the_whole_file(tmp_path):
    root = project(tmp_path, toml='\n[storage]\nlog_prompts = "full"\n')

    async def main():
        async with dev(root) as d:
            await d.say("marker-of-the-tenant")
            assert b"marker-of-the-tenant" in d.raw()

    go(main())

    def purge(*extra):
        out = subprocess.run([sys.executable, "-m", "epigram.cli.main", "purge", "--tenant", "dev", "--json", *extra], cwd=root,
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out)["data"]["deleted"]["dev_recorder"]

    n = purge("--dry-run")
    assert n >= 2 and (root / "epigram-data" / "dev-recorder.db").exists()
    assert purge("--yes") == n
    assert list((root / "epigram-data").glob("dev-recorder*")) == []
    assert purge("--yes") == 0


PROBE = """
import asyncio, json, logging, sys, threading
from epigram.app import create_app

async def main():
    before = logging.getLogRecordFactory()
    app = create_app(sys.argv[1], sys.argv[2])
    app.print_dev_key = False
    app.asgi()
    await app.startup()
    print(json.dumps({
        "modules": [m for m in sys.modules if m.startswith("epigram.") and ("dev_" in m or m.endswith("scrub"))],
        "threads": [t.name for t in threading.enumerate() if "recorder" in t.name],
        "factory": logging.getLogRecordFactory() is before, "recorder": app.recorder is None,
        "pipeline": app.pipeline.recorder is None}))
    await app.shutdown()

asyncio.run(main())
"""


@pytest.mark.parametrize("profile", ["prod", "test", "dev"])
def test_only_the_dev_profile_has_a_recorder(tmp_path, profile):
    root = project(tmp_path)
    out = subprocess.run([sys.executable, "-c", PROBE, str(root), profile], capture_output=True, text=True, check=True)
    seen = json.loads(out.stdout)
    assert (root / "epigram-data" / "metadata.db").exists()
    assert (root / "epigram-data" / "dev-recorder.db").exists() is (profile == "dev")
    if profile == "dev":
        assert seen["modules"] and seen["threads"] and not seen["factory"]
    else:
        assert seen == {"modules": [], "threads": [], "factory": True, "recorder": True, "pipeline": True}


def test_entries_survive_a_restart_of_epigram_dev(tmp_path):
    root = project(tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "epigram.cli.main", "dev", "--port", str(port)], cwd=root,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # the output holds the dev key
    key = root / "epigram-data" / "dev-key.txt"

    def post(path):
        for _ in range(200):
            try:
                r = httpx.post(f"http://127.0.0.1:{port}{path}", json=chat_body("hello"), timeout=5, trust_env=False,
                               headers={"Authorization": f"Bearer {key.read_text().strip()}"})
                if r.status_code == 200:
                    return r.headers["x-request-id"]
            except (httpx.HTTPError, OSError):
                pass
            time.sleep(0.1)
        raise AssertionError(path)

    try:
        first = post("/chat")
        (root / "app/routes/again.py").write_text((root / "app/routes/chat.py").read_text())
        second = post("/again")
    finally:
        proc.terminate()
        proc.wait(timeout=20)
    from epigram.storage import dev_sqlite

    path = Path(root / "epigram-data" / "dev-recorder.db")
    assert {c["request_id"] for c in dev_sqlite.find(path, "model")} == {first, second}


def test_a_console_call_is_recorded(tmp_path):
    from epigram.config import load_config
    from epigram.console import Session

    async def main():
        names: dict = {}
        session = Session(load_config(project(tmp_path), "dev"), names, lambda text: None)
        await session.start()
        try:
            await names["models"]["fast"].complete([Message(role="user", content="hello")])
            rec = session.app.recorder
            [call] = await asyncio.to_thread(rec.list_model_calls)
            assert (call["route"], call["answer"]) == ("console", "Hello from mock")
        finally:
            await session.stop()

    go(main())


def test_log_lines_are_filtered_and_paged(tmp_path):
    async def main():
        async with dev(project(tmp_path)) as d:
            a, b = await d.say("one"), await d.say("two")
            await d.say("crash")

            async def lines(**wanted):
                return await asyncio.to_thread(lambda: d.rec.list_logs(**wanted))

            shop = await lines(logger="shop")
            assert [x["message"] for x in shop] == ["asked: crash", "asked: two", "asked: one"]
            assert (shop[0]["file"], shop[0]["level"]) == ("app/routes/chat.py", "WARNING")
            assert [x["request_id"] for x in shop[1:]] == [b.headers["x-request-id"], a.headers["x-request-id"]]
            assert {x["level"] for x in await lines(level="error")} == {"ERROR"}
            assert len(await lines(text="asked: t")) == 1
            assert [x["message"] for x in await lines(request_id=a.headers["x-request-id"])] == ["asked: one"]
            assert [x["id"] for x in await lines(logger="shop", after=shop[1]["id"])] == [shop[0]["id"]]
            assert [x["id"] for x in await lines(logger="shop", before=shop[1]["id"])] == [shop[2]["id"]]

    go(main())


def test_a_line_written_while_muted_is_not_recorded(tmp_path):
    async def main():
        import logging

        from epigram.observe.dev_recorder import muted

        async with dev(project(tmp_path)) as d:
            log = logging.getLogger("shop")
            with muted():
                log.warning("needle one")
                await asyncio.to_thread(log.warning, "needle two")
            log.warning("kept")
            assert [x["message"] for x in await asyncio.to_thread(lambda: d.rec.list_logs(logger="shop"))] == ["kept"]
            assert b"needle" not in d.raw()

    go(main())
