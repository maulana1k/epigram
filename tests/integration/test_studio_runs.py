"""The Runs page of epigram Studio: listing agent runs and deciding on their calls (decisions A35 and A38).

Real SQLite and the whole app in the dev profile; only the model is scripted."""

from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, write_app
from epigram.app import create_app
from epigram.models.toolcalls import ToolCall, ToolDelta
from epigram.runtime.auth import create_key
from epigram.studio import scripts
from epigram.studio.api.runs import _arguments_text
from epigram.types import Delta, Usage

ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.run(req.messages, tools=["refund_order"])
"""
TOOLS = '''
from epigram import tool

RAN = []


@tool(writes=True)
async def refund_order(order_id: int, note: str = "") -> str:
    """Refund an order."""
    RAN.append(order_id)
    return "a private result"
'''
API = "/_epigram/api/runs"
STUDIO = {"X-Epigram-Studio": "1"}
ANSWER = [Delta(text="It is refunded"), Delta(finish_reason="stop", usage=Usage(20, 5))]
BIG = 12345678901234567890  # a browser would round it


def asks(*order_ids):
    calls = tuple(ToolCall(f"m{i}", "refund_order", json.dumps({"order_id": o})) for i, o in enumerate(order_ids))
    return [ToolDelta(finish_reason="stop", usage=Usage(10, 5), calls=calls)]


class Studio:
    """The app in the dev profile, with a client on loopback and a model that plays `turns`."""

    def __init__(self, root, turns=(), profile="dev", peer="127.0.0.1"):
        self.root, self.turns, self.profile, self.peer = root, list(turns), profile, peer

    async def __aenter__(self):
        self.app = create_app(str(self.root), self.profile)
        asgi = self.app.asgi()
        await self.app.startup()
        model = self.app.registry.get("fast")._models[0]
        type(model).supports_tools = True

        async def stream(messages, **opts):
            for d in self.turns.pop(0):
                yield d

        model.stream = stream
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi, client=(self.peer, 50000)),
                                        base_url="http://localhost")
        return self

    async def js(self) -> str:
        """Every script file of the page as one text."""
        answers = [await self.client.get(f"/_epigram/{name}") for name in scripts()]
        assert all(r.status_code == 200 for r in answers)
        return "\n".join(r.text for r in answers)

    async def __aexit__(self, *exc):
        await self.client.aclose()
        await self.app.shutdown()

    async def start_run(self, tenant="acme"):
        raw, _ = await create_key(self.app.store, tenant, "api")
        r = await self.client.post("/support", json=chat_body("refund it", stream=False),
                                   headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 200, r.text
        return r.json()["run"]["id"]

    async def detail(self, run_id):
        r = await self.client.get(f"{API}/{run_id}")
        assert r.status_code == 200, r.text
        return r.json()

    async def decide(self, run_id, action, call_id, headers=STUDIO, status="waiting"):
        return await self.client.post(f"{API}/{run_id}/{action}", json={"call_id": call_id, "status": status}, headers=headers)

    async def settled(self, run_id):
        for _ in range(300):
            body = await self.detail(run_id)
            if body["state"] != "running":
                return body
            await asyncio.sleep(0.01)
        raise AssertionError(body)

    @property
    def ran(self):
        return sys.modules["app.tools.orders"].RAN


@pytest.fixture
def root(tmp_path):
    return write_app(tmp_path / "proj", BASE_TOML, {"app/routes/support.py": ROUTE, "app/tools/orders.py": TOOLS})


def go(coro):
    asyncio.run(coro)


def test_list_puts_waiting_runs_first_and_names_the_tenant(root):
    async def main():
        async with Studio(root, [asks(7), ANSWER]) as s:
            waiting = await s.start_run()
            done = await s.start_run("globex")  # newer, but it waits for nobody
            body = (await s.client.get(API)).json()
            assert body["tools"] == ["refund_order"]
            assert [(r["run_id"], r["tenant"], r["state"], r["open_tools"]) for r in body["runs"]] == [
                (waiting, "acme", "waiting_approval", ["refund_order"]), (done, "globex", "completed", [])]
            assert "refund it" not in json.dumps(body)  # what the user said is not listed

    go(main())


def test_detail_shows_the_call_exactly_and_never_the_history(root):
    async def main():
        async with Studio(root, [asks(BIG), ANSWER]) as s:
            run_id = await s.start_run()
            body = await s.detail(run_id)
            assert (body["tenant"], body["route"], body["state"], body["steps"], body["max_steps"]) == (
                "acme", "/support", "waiting_approval", 1, 8)
            assert body["expires_at"] > 0
            (call,) = body["calls"]
            assert (call["tool"], call["writes"], call["status"], call["step"]) == ("refund_order", True, "waiting", 1)
            assert call["arguments"] == f'{{\n  "order_id": {BIG}\n}}'
            await s.decide(run_id, "approve", call["id"])
            after = await s.settled(run_id)
            assert after["text"] == "It is refunded" and after["calls"][0]["status"] == "done"
            assert "private result" not in json.dumps(after) and "refund it" not in json.dumps(after)
            missing = await s.client.get(f"{API}/nope")
            assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"

    go(main())


def test_a_run_that_ends_while_it_is_read_is_never_completed_without_its_answer(root):
    async def main():
        async with Studio(root, [asks(7), ANSWER]) as s:
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            store, may_answer = s.app.runs.store, asyncio.Event()
            model = s.app.registry.get("fast")._models[0]
            real_get, real_stream = store.get, model.stream

            async def stream(messages, **opts):
                await may_answer.wait()
                async for d in real_stream(messages, **opts):
                    yield d

            async def get(tenant_id, wanted):
                """The run ends right after the first read that finds it running."""
                record = await real_get(tenant_id, wanted)
                in_the_run = asyncio.current_task().get_name().startswith("epigram-run-")
                if record.state == "running" and not in_the_run and not may_answer.is_set():
                    may_answer.set()
                    async with asyncio.timeout(5):
                        while (await real_get(tenant_id, wanted)).state == "running":
                            await asyncio.sleep(0.005)
                return record

            model.stream = stream
            await s.decide(run_id, "approve", call)
            store.get = get
            body = await s.detail(run_id)
            assert may_answer.is_set()
            assert (body["state"], body["text"], body["finished_at"]) == ("running", None, None)
            after = await s.settled(run_id)
            assert (after["state"], after["text"]) == ("completed", "It is refunded")

    go(main())


def test_approve_runs_the_tool_once_and_the_second_decision_is_a_conflict(root):
    async def main():
        async with Studio(root, [asks(7), ANSWER]) as s:
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            answers = await asyncio.gather(s.decide(run_id, "approve", call), s.decide(run_id, "reject", call),
                                           s.decide(run_id, "approve", call))
            # The first to arrive wins, whichever it is; the store takes one decision.
            assert sorted(a.status_code for a in answers) == [200, 409, 409]
            lost = next(a for a in answers if a.status_code == 409).json()["error"]
            assert lost["code"] == "run_conflict" and "does not wait for a decision" in lost["message"]
            approved = answers[1].status_code != 200
            after = await s.settled(run_id)
            assert after["state"] == "completed" and s.ran == ([7] if approved else [])
            assert after["calls"][0]["decided_by"] == "studio"

    go(main())


def test_approve_runs_the_tool_once(root):
    async def main():
        async with Studio(root, [asks(7), ANSWER]) as s:
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            assert s.ran == []
            assert (await s.decide(run_id, "approve", call)).status_code == 200
            assert (await s.settled(run_id))["state"] == "completed" and s.ran == [7]
            assert (await s.decide(run_id, "approve", call)).status_code == 409
            assert s.ran == [7]

    go(main())


def test_reject_does_not_run_the_tool(root):
    async def main():
        async with Studio(root, [asks(7), ANSWER]) as s:
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            assert (await s.decide(run_id, "reject", call)).status_code == 200
            after = await s.settled(run_id)
            assert after["state"] == "completed" and s.ran == []
            assert (after["calls"][0]["status"], after["calls"][0]["left_unknown"]) == ("rejected", False)

    go(main())


def test_the_run_waits_for_every_call(root):
    async def main():
        async with Studio(root, [asks(7, 8), ANSWER]) as s:
            run_id = await s.start_run()
            first, second = [c["id"] for c in (await s.detail(run_id))["calls"]]
            body = (await s.decide(run_id, "approve", first)).json()
            assert body["state"] == "waiting_approval" and [c["status"] for c in body["calls"]] == ["ready", "waiting"]
            assert s.ran == []
            await s.decide(run_id, "reject", second)
            assert (await s.settled(run_id))["state"] == "completed" and s.ran == [7]

    go(main())


def test_a_key_with_the_scope_approve_made_in_studio(root):
    async def main():
        async with Studio(root, [asks(7), ANSWER]) as s:
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            page = await s.js()
            made = {}
            for scope in ("api", "admin", "approve"):
                assert f'value: "{scope}"' in page  # the form offers it
                r = await s.client.post("/_epigram/api/keys", json={"tenant": "acme", "scope": scope}, headers=STUDIO)
                assert r.status_code == 201 and r.json()["scope"] == scope
                made[scope] = {"Authorization": f"Bearer {r.json()['key']}"}
            refused = await s.client.post("/support", json=chat_body("hi", stream=False), headers=made["approve"])
            assert refused.status_code == 403  # it cannot call the routes
            read = await s.client.get(f"/runs/{run_id}", headers=made["approve"])
            assert read.status_code == 200 and read.json()["state"] == "waiting_approval"
            url, body = f"/runs/{run_id}/approve", {"call_id": call, "status": "waiting"}
            assert (await s.client.post(url, json=body, headers=made["api"])).status_code == 403 and s.ran == []
            assert (await s.client.post(url, json=body, headers=made["approve"])).status_code == 200
            after = await s.settled(run_id)
            assert after["state"] == "completed" and s.ran == [7] and after["calls"][0]["decided_by"] != "studio"

    go(main())


def test_a_bad_decision_is_refused(root):
    async def main():
        async with Studio(root, [asks(7)]) as s:
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            for action in ("approve", "reject"):
                r = await s.decide(run_id, action, call, headers={})
                assert r.status_code == 403 and "X-Epigram-Studio" in r.json()["error"]["message"]
                for body in ({}, {"call_id": call}, {"call_id": call, "status": "ready"},
                             {"call_id": call, "status": "waiting", "more": 1}, []):
                    r = await s.client.post(f"{API}/{run_id}/{action}", json=body, headers=STUDIO)
                    assert r.status_code == 422, body
                assert (await s.decide(run_id, action, "nope")).status_code == 404
                assert (await s.decide("nope", action, call)).status_code == 404
            assert (await s.detail(run_id))["calls"][0]["status"] == "waiting" and s.ran == []

    go(main())


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_needs_review(root, action):
    async def main():
        async with Studio(root, [asks(7)]) as s:
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            # As a crash leaves it: approved, started, and nobody knows whether the tool did its work.
            store = s.app.runs.store
            assert await store.decide(None, run_id, call, True, status="waiting", by="studio") and await store.claim(call)
        async with Studio(root, [ANSWER]) as s:  # the start finds the call that was cut off
            (row,) = (await s.client.get(API)).json()["runs"]
            assert (row["state"], row["open_tools"], row["expires_at"]) == ("needs_review", ["refund_order"], None)
            assert (await s.detail(run_id))["calls"][0]["status"] == "unknown" and s.ran == []
            stale = await s.decide(run_id, action, call)  # by a person who still sees it waiting
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "run_conflict"
            assert (await s.detail(run_id))["state"] == "needs_review" and s.ran == []
            assert (await s.decide(run_id, action, call, status="unknown")).status_code == 200
            after = await s.settled(run_id)
            assert after["state"] == "completed" and s.ran == ([7] if action == "approve" else [])
            # Left as it is: `rejected`, but not shown as a call that never ran.
            assert after["calls"][0]["left_unknown"] is (action == "reject")

    go(main())


def test_the_page_sends_the_status_that_the_dialog_showed(root):
    async def main():
        async with Studio(root) as s:
            page = await s.js()
            assert "body: { call_id: c.id, status: c.status }" in page

    go(main())


def test_with_off_a_run_that_ended_shows_its_answer_but_no_arguments(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML + '\n[storage]\nlog_prompts = "off"\n',
                     {"app/routes/support.py": ROUTE, "app/tools/orders.py": TOOLS})

    async def main():
        async with Studio(root, [asks(7), ANSWER]) as s:
            run_id = await s.start_run()
            (call,) = (await s.detail(run_id))["calls"]
            assert call["arguments"] == '{\n  "order_id": 7\n}'
            assert (await s.decide(run_id, "approve", call["id"])).status_code == 200
            after = await s.settled(run_id)
            assert (after["state"], after["text"], after["calls"][0]["arguments"]) == ("completed", "It is refunded", "")
            assert (after["calls"][0]["tool"], after["calls"][0]["status"]) == ("refund_order", "done")

    go(main())


def test_an_expired_request_cannot_be_approved(root):
    async def main():
        async with Studio(root, [asks(7)]) as s:
            s.app.runs.store.ttl_s = -1
            run_id = await s.start_run()
            call = (await s.detail(run_id))["calls"][0]["id"]
            r = await s.decide(run_id, "approve", call)
            assert r.status_code == 409 and "did not run" in r.json()["error"]["message"]
            assert (await s.detail(run_id))["state"] == "expired" and s.ran == []

    go(main())


def test_an_app_without_tools_and_without_a_run_host(tmp_path):
    async def main():
        app_root = write_app(tmp_path / "plain", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})
        async with Studio(app_root) as s:
            assert (await s.client.get(API)).json() == {"runs": [], "tools": [], "limit": 100}
            assert (await s.client.get(f"{API}/nope")).status_code == 404
            host, s.app.runs = s.app.runs, None
            for r in (await s.client.get(API), await s.client.get(f"{API}/x"), await s.decide("x", "approve", "y")):
                assert r.status_code == 503 and r.json()["error"]["code"] == "upstream_unavailable"
            s.app.runs = host

    go(main())


@pytest.mark.parametrize("where", [{"profile": "test"}, {"peer": "203.0.113.7"}])
def test_only_on_loopback_in_dev(root, where):
    async def main():
        async with Studio(root, [asks(7)], **where) as s:
            run_id = await s.start_run()
            call = (await s.app.runs.store.calls(run_id))[0].id
            for r in (await s.client.get(API), await s.client.get(f"{API}/{run_id}"), await s.decide(run_id, "approve", call)):
                assert r.status_code == 404
            assert s.ran == []

    go(main())


def test_arguments_text():
    assert _arguments_text('{"a": 1e2, "b": "é <b>"}') == '{\n  "a": 100.0,\n  "b": "é <b>"\n}'
    # Characters that hide or reorder text are shown as escapes, also a lone surrogate, which has no UTF-8 form.
    assert _arguments_text(json.dumps({"to": "a\u202eb\u200b\u00a0\ud800\U000e0041"})) == (
        '{\n  "to": "a\\u202eb\\u200b\\u00a0\\ud800\\udb40\\udc41"\n}')
    assert _arguments_text("not json") == "not json"
