"""Agent runs through the whole app: HTTP, real SQLite, a scripted model, and a restart in the middle."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from _harness import BASE_TOML, chat_body, parse_sse, read_events, write_app
from epigram.app import create_app
from epigram.errors import StartupError
from epigram.models.toolcalls import ToolCall, ToolDelta
from epigram.runtime.auth import create_key
from epigram.types import Delta, Usage

ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.run(req.messages, tools=["find_order", "refund_order"])
"""
TOOLS = '''
from epigram import Context, tool

RAN = []


@tool(writes=False)
async def find_order(order_id: str) -> dict:
    """Find an order."""
    RAN.append(("find", order_id))
    return {"order": order_id, "status": "late"}


@tool(writes=True)
async def refund_order(order_id: str, ctx: Context) -> str:
    """Refund an order."""
    RAN.append(("refund", order_id, ctx.tenant.name))
    return "refunded"
'''


def asks(name, args='{"order_id": "7"}'):
    return [ToolDelta(finish_reason="stop", usage=Usage(10, 5), calls=(ToolCall("m1", name, args),))]


ANSWER = [Delta(text="It is "), Delta(text="refunded"), Delta(finish_reason="stop", usage=Usage(20, 5))]


class Server:
    def __init__(self, root, turns):
        self.root, self.turns, self.seen = root, turns, []

    async def __aenter__(self):
        self.app = create_app(str(self.root), "test")
        self.app.asgi()
        await self.app.startup()
        model = self.app.registry.get("fast")._models[0]
        type(model).supports_tools = True

        async def stream(messages, **opts):
            self.seen.append((messages, opts))
            for d in self.turns.pop(0):
                yield d

        model.stream = stream
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app.asgi()), base_url="http://t")
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()
        await self.app.shutdown()

    async def key(self, scope="api", tenant="acme"):
        raw, record = await create_key(self.app.store, tenant, scope)
        return {"Authorization": f"Bearer {raw}"}, record

    async def settled(self, run_id, headers):
        for _ in range(200):
            body = (await self.client.get(f"/runs/{run_id}", headers=headers)).json()
            if body["state"] != "running":
                return body
            await asyncio.sleep(0.01)
        raise AssertionError(body)

    @property
    def ran(self):
        import sys

        return sys.modules["app.tools.orders"].RAN


@pytest.fixture
def root(tmp_path):
    return write_app(tmp_path / "proj", BASE_TOML, {"app/routes/support.py": ROUTE, "app/tools/orders.py": TOOLS})


def go(coro):
    asyncio.run(coro)


def seen(run):
    """The decision of a person who looks at the first open call of `run`."""
    call = run["calls"][0]
    return {"call_id": call["id"], "status": call["status"]}


def test_a_lookup_answers_in_one_request(root):
    async def main():
        async with Server(root, [asks("find_order"), ANSWER]) as s:
            headers, _ = await s.key()
            r = await s.client.post("/support", json=chat_body("where is 7?"), headers=headers)
            events = parse_sse(r.text)
            assert [(e, d.get("status")) for e, d in events if e == "tool"] == [("tool", "started"), ("tool", "done")]
            assert "order_id" not in r.text  # progress shows no arguments
            done = events[-1][1]
            assert done["run"]["state"] == "completed" and done["run"]["calls"] == []
            assert done["usage"]["tokens_in"] == 30  # both steps are charged to the request
            assert [t.name for t in s.seen[0][1]["_tools"]] == ["find_order", "refund_order"]
            result = s.seen[1][0][-1].results[0].content
            assert '"late"' in result and result != '{"order":"7","status":"late"}'  # marked as data
            assert s.seen[0][1]["system"] == s.seen[1][1]["system"]
            body = (await s.client.get(f"/runs/{done['run']['id']}", headers=headers)).json()
            assert body["text"] == "It is refunded" and body["steps"] == 2

    go(main())


@pytest.mark.parametrize("stream", [True, False])
def test_a_change_waits_for_another_key_and_survives_a_restart(root, stream):
    async def main():
        async with Server(root, [asks("refund_order")]) as s:
            headers, _ = await s.key()
            admin, _ = await s.key("admin")
            approver, _ = await s.key("approve")
            other, _ = await s.key("approve", "globex")
            r = await s.client.post("/support", json=chat_body("refund 7", stream=stream), headers=headers)
            run = (parse_sse(r.text)[-1][1] if stream else r.json())["run"]
            assert run["state"] == "waiting_approval"
            (call,) = run["calls"]
            assert call["tool"] == "refund_order" and call["arguments"] == {"order_id": "7"}
            url, body = f"/runs/{run['id']}", {"call_id": call["id"], "status": "waiting"}
            assert (await s.client.post(url + "/approve", json=body, headers=headers)).status_code == 403
            assert (await s.client.post(url + "/approve", json=body, headers=other)).status_code == 404
            assert (await s.client.get(url, headers=other)).status_code == 404
            assert (await s.client.post(url + "/approve", json=body | {"call_id": "nope"}, headers=admin)).status_code == 404
            for bad in ({}, {"call_id": call["id"]}, {"status": "waiting"}, body | {"status": "ready"}, body | {"status": None}):
                r = await s.client.post(url + "/approve", json=bad, headers=admin)
                assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_request"), bad
            assert (await s.client.post("/support", json=chat_body(), headers=approver)).status_code == 403
            assert s.ran == []
        async with Server(root, [ANSWER]) as s:
            answers = await asyncio.gather(
                *(s.client.post(url + "/approve", json=body, headers=approver) for _ in range(5)))
            assert sorted(a.status_code for a in answers) == [200, 409, 409, 409, 409]
            assert next(a for a in answers if a.status_code == 409).json()["error"]["code"] == "run_conflict"
            after = await s.settled(run["id"], headers)
            assert (after["state"], after["text"]) == ("completed", "It is refunded")
            assert s.ran == [("refund", "7", "acme")]
        first, second = [e for e in read_events(root) if e["route"] == "/support" and e["status"] == 200]
        assert (second["method"], second["request_id"], second["tokens_in"]) == ("RUN", run["id"], 20)
        tools = [sp for sp in second["trace"]["spans"] if sp["name"] == "epigram.tool"]
        assert [sp["attrs"] for sp in tools] == [{"tool": "refund_order", "outcome": "done"}]
        assert not [sp for sp in first["trace"]["spans"] if sp["name"] == "epigram.tool"]

    go(main())


def test_a_key_cannot_approve_its_own_run(root):
    async def main():
        async with Server(root, [asks("refund_order")]) as s:
            admin, _ = await s.key("admin")
            run = (await s.client.post("/support", json=chat_body(stream=False), headers=admin)).json()["run"]
            r = await s.client.post(f"/runs/{run['id']}/approve", json=seen(run), headers=admin)
            assert r.status_code == 403 and "started a run" in r.json()["error"]["message"]
            assert s.ran == []

    go(main())


def test_a_rejected_call_and_a_revoked_key(root):
    async def main():
        async with Server(root, [asks("refund_order"), ANSWER, asks("refund_order")]) as s:
            headers, key = await s.key()
            approver, _ = await s.key("approve")
            for action, state in (("reject", "completed"), ("approve", "failed")):
                run = (await s.client.post("/support", json=chat_body(stream=False), headers=headers)).json()["run"]
                if action == "approve":
                    await s.app.store.revoke_key(key.id)
                r = await s.client.post(f"/runs/{run['id']}/{action}", json=seen(run), headers=approver)
                assert r.status_code == 200
                after = await s.settled(run["id"], approver)
                assert after["state"] == state
            assert after["reason"] == "key_revoked" and s.ran == []

    go(main())


def test_the_kept_answer_passes_the_output_guard(root):
    secret = "ghp_" + "a1B2" * 9  # made up, in the shape of a token

    async def main():
        async with Server(root, [asks("refund_order"), [Delta(text=f"key {secret}"), ANSWER[-1]]]) as s:
            headers, _ = await s.key()
            approver, _ = await s.key("approve")
            run = (await s.client.post("/support", json=chat_body(stream=False), headers=headers)).json()["run"]
            await s.client.post(f"/runs/{run['id']}/approve", json=seen(run), headers=approver)
            after = await s.settled(run["id"], headers)
            assert after["state"] == "completed" and secret not in after["text"]

    go(main())


def test_an_unknown_tool_name_and_a_reserved_path(root):
    async def main():
        (root / "app/routes/support.py").write_text(ROUTE.replace("find_order", "fnd_order"))
        async with Server(root, []) as s:
            headers, _ = await s.key()
            assert (await s.client.post("/support", json=chat_body(), headers=headers)).status_code == 500
        (root / "app/routes/runs.py").write_text("async def get() -> dict:\n    return {}\n")
        with pytest.raises(StartupError, match="reserved"):
            create_app(str(root), "test").asgi()

    go(main())


EMAIL = "jane.doe@example.com"
MAILED = [Delta(text=f"Refunded and sent to {EMAIL}"), Delta(finish_reason="stop", usage=Usage(20, 5))]


@pytest.mark.parametrize(("mode", "kept", "after_restart"), [
    ("off", f"Refunded and sent to {EMAIL}", None),
    ("redacted", "Refunded and sent to <EMAIL>", "Refunded and sent to <EMAIL>"),
    ("full", f"Refunded and sent to {EMAIL}", f"Refunded and sent to {EMAIL}"),
])
def test_a_client_gets_the_answer_of_an_approved_run(tmp_path, mode, kept, after_restart):
    root = write_app(tmp_path / "proj", BASE_TOML + f'\n[storage]\nlog_prompts = "{mode}"\n',
                     {"app/routes/support.py": ROUTE, "app/tools/orders.py": TOOLS})

    async def main():
        async with Server(root, [asks("refund_order", f'{{"order_id": "{EMAIL}"}}'), MAILED]) as s:
            headers, _ = await s.key()
            approver, _ = await s.key("approve")
            run = (await s.client.post("/support", json=chat_body(EMAIL, stream=False), headers=headers)).json()["run"]
            url = f"/runs/{run['id']}"
            waiting = (await s.client.get(url, headers=approver)).json()
            assert waiting["calls"][0]["arguments"] == {"order_id": EMAIL}  # a person sees what the tool will get
            assert (await s.client.post(url + "/approve", json=seen(run), headers=approver)).status_code == 200
            after = await s.settled(run["id"], headers)
            assert (after["state"], after["text"], after["calls"], after["steps"]) == ("completed", kept, [], 2)
            assert s.ran == [("refund", EMAIL, "acme")]
            record, (call,) = await s.app.runs.store.get(None, run["id"]), await s.app.runs.store.calls(run["id"])
            stored = repr([record.history, record.options, record.answer, call.arguments, call.result])
            assert (EMAIL in stored) is (mode == "full")
            assert (call.tool, call.status) == ("refund_order", "done") and record.cost_usd > 0
            if mode == "off":
                assert (record.history, record.answer, call.arguments, call.result) == ({}, None, "", None)
        async with Server(root, []) as s:
            assert (await s.client.get(url, headers=headers)).json()["text"] == after_restart

    go(main())


def test_with_off_an_answer_that_the_request_delivered_is_not_kept(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML + '\n[storage]\nlog_prompts = "off"\n',
                     {"app/routes/support.py": ROUTE, "app/tools/orders.py": TOOLS})

    async def main():
        async with Server(root, [asks("find_order"), ANSWER]) as s:
            headers, _ = await s.key()
            r = (await s.client.post("/support", json=chat_body(stream=False), headers=headers)).json()
            assert r["text"] == "It is refunded" and r["run"]["state"] == "completed"
            body = (await s.client.get(f"/runs/{r['run']['id']}", headers=headers)).json()
            assert (body["state"], body["text"]) == ("completed", None)

    go(main())


def test_with_off_a_run_that_expired_keeps_no_text(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML + '\n[storage]\nlog_prompts = "off"\n',
                     {"app/routes/support.py": ROUTE, "app/tools/orders.py": TOOLS})

    async def main():
        async with Server(root, [asks("refund_order")]) as s:
            headers, _ = await s.key()
            approver, _ = await s.key("approve")
            s.app.runs.store.ttl_s = -1
            run = (await s.client.post("/support", json=chat_body(stream=False), headers=headers)).json()["run"]
            url = f"/runs/{run['id']}"
            r = await s.client.post(url + "/approve", json=seen(run), headers=approver)
            assert (r.status_code, r.json()["error"]["code"]) == (409, "run_conflict")
            body = (await s.client.get(url, headers=headers)).json()
            assert (body["state"], body["reason"], body["text"], body["calls"]) == ("expired", "approval_expired", None, [])
            record = await s.app.runs.store.get(None, run["id"])
            assert record.history == {} and s.ran == []

    go(main())


@pytest.mark.parametrize("stream", [True, False])
def test_the_run_id_is_a_response_header(root, stream):
    async def main():
        async with Server(root, [asks("refund_order"), ANSWER]) as s:
            headers, _ = await s.key()
            for state in ("waiting_approval", "completed"):
                async with s.client.stream("POST", "/support", json=chat_body(stream=stream), headers=headers) as r:
                    run_id = r.headers["X-Epigram-Run-Id"]
                    assert (await s.client.get(f"/runs/{run_id}", headers=headers)).status_code == 200
                    text = (await r.aread()).decode()
                run = parse_sse(text)[-1][1]["run"] if stream else r.json()["run"]
                assert (run["id"], run["state"]) == (run_id, state)
            refused = await s.client.post("/support", json=chat_body(stream=stream))
            assert refused.status_code == 401 and "X-Epigram-Run-Id" not in refused.headers

    go(main())


@pytest.mark.parametrize("stream", [True, False])
def test_an_error_after_the_run_was_saved_has_its_id(root, stream):
    async def main():
        async with Server(root, []) as s:  # the first model call fails
            headers, _ = await s.key()
            r = await s.client.post("/support", json=chat_body(stream=stream), headers=headers)
            assert r.status_code >= 500
            run = await s.client.get(f"/runs/{r.headers['X-Epigram-Run-Id']}", headers=headers)
            assert run.status_code == 200 and run.json()["state"] == "failed"

    go(main())


def test_a_decision_on_a_status_that_changed_runs_nothing(root):
    async def main():
        async with Server(root, [asks("refund_order")]) as s:
            headers, _ = await s.key()
            approver, _ = await s.key("approve")
            run = (await s.client.post("/support", json=chat_body(stream=False), headers=headers)).json()["run"]
            url, body = f"/runs/{run['id']}", seen(run)
            for action in ("approve", "reject"):
                r = await s.client.post(f"{url}/{action}", json=body | {"status": "unknown"}, headers=approver)
                assert (r.status_code, r.json()["error"]["code"]) == (409, "run_conflict")
            assert (await s.client.get(url, headers=headers)).json()["calls"][0]["status"] == "waiting"
            # Someone else approved it, and the server went down while the tool ran.
            store = s.app.runs.store
            assert await store.decide(None, run["id"], body["call_id"], True, status="waiting", by="studio")
            assert await store.claim(body["call_id"])
        async with Server(root, [ANSWER]) as s:
            assert (await s.client.get(url, headers=headers)).json()["state"] == "needs_review"
            r = await s.client.post(url + "/approve", json=body, headers=approver)
            assert (r.status_code, r.json()["error"]["code"]) == (409, "run_conflict") and s.ran == []
            both = await asyncio.gather(*(s.client.post(url + "/approve", json=body | {"status": "unknown"}, headers=approver)
                                          for _ in range(2)))
            assert sorted(x.status_code for x in both) == [200, 409]
            assert (await s.settled(run["id"], headers))["state"] == "completed" and len(s.ran) == 1

    go(main())
