"""The Build pages of epigram Studio: Playground, Routes, Prompts and Evals.

The whole app in the dev profile with real SQLite and event logs; only the models are mocks. No text here is about a
real person."""

from __future__ import annotations

import asyncio
import tomllib

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, read_events, write_app
from epigram.cli import cmd_doctor
from epigram.evals.suite import discover_suites
from epigram.types import Delta, Usage
from test_studio_runs import Studio

pytestmark = pytest.mark.anyio
API = "/_epigram/api"
HEAD = {"X-Epigram-Studio": "1"}

# `cloud` is hosted: it needs a key to start and is never called by these tests.
TOML = BASE_TOML + """
[models.cloud]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 1.0

[models.judge]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
"""

AGENT = """
from epigram import Chat, Context, chat, guard, stream

OFFERED = ["look_up", "change_it"]


@chat(model="fast", prompt="support@v1", max_tokens=64, temperature=0.2)
@guard.input(pii="block", detectors=["email"])
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.run(req.messages, tools=OFFERED)
"""
OPEN = """
from epigram import Context, policy


@policy(unsafe_public=True)
async def get(ctx: Context) -> dict[str, bool]:
    return {"ok": True}
"""
TOOLS = '''
from epigram import tool


@tool(writes=False)
async def look_up(order_id: int, note: str = "") -> dict:
    """Look an order up."""
    return {"order": order_id, "note": note}


@tool(writes=True)
async def change_it(order_id: int) -> str:
    """Change an order."""
    return "changed"
'''
PROMPT = """+++
variables = ["name", "topic"]
model = "fast"
+++
You help {{ name }} with {{ topic }}.
"""
SUITE = """
prompt = "support"
model = "%s"

[[cases]]
vars = { name = "Ada", topic = "orders" }
expect = [{ scorer = "contains", value = "word" }]

[[cases]]
vars = { name = "Bo", topic = "returns" }
expect = [{ scorer = "contains", value = "word" }]
"""
ROUTE_SUITE = """
route = "/chat"

[[cases]]
input = "hello"
expect = [{ scorer = "contains", value = "a" }]
"""
SECRET = "build-test-value-0123456789"  # an invented value, to see that it never reaches the page


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    return write_app(tmp_path / "proj", TOML, {
        "app/routes/chat.py": CHAT_ROUTE, "app/routes/agent.py": AGENT, "app/routes/open.py": OPEN,
        "app/tools/orders.py": TOOLS, "prompts/support.v1.md": PROMPT,
        "evals/free.toml": SUITE % "judge", "evals/dear.toml": SUITE % "fast", "evals/paid.toml": SUITE % "cloud", "evals/route.toml": ROUTE_SUITE,
        "evals/bad.toml": "prompt = 3\n"})


async def get(s, path, status=200):
    r = await s.client.get(API + path)
    assert r.status_code == status, r.text
    return r.json()


async def post(s, path, body, status=200):
    r = await s.client.post(API + path, json=body, headers=HEAD)
    assert r.status_code == status, r.text
    return r.json()


# ---------- routes ----------

async def test_a_route_row_says_what_the_route_uses(root):
    async with Studio(root) as s:
        rows = {r["path"]: r for r in (await get(s, "/routes"))["routes"]}
        agent = rows["/agent"]
        assert agent["prompt"] == "support@v1" and agent["file"] == "app/routes/agent.py"
        assert agent["tools"] == [{"name": "look_up", "writes": False}, {"name": "change_it", "writes": True}]
        lines = (root / "app/routes/agent.py").read_text().splitlines()
        assert lines[agent["line"] - 1].startswith("@chat")
        assert rows["/open"]["unsafe"] == ["unsafe_public"] and rows["/chat"]["tools"] == []


async def test_route_detail_shows_limits_and_the_guards_doctor_prints(root):
    async with Studio(root) as s:
        d = await get(s, "/routes/detail?method=POST&path=/agent")
        assert d["handler"] == "post" and d["models"][0]["name"] == "fast"
        assert d["limits"]["max_tokens"] == 64 and d["limits"]["temperature"] == 0.2 and d["limits"]["auth"] is True
        spec = next(r for r in s.app.routes if r.path == "/agent")
        entry = cmd_doctor.guard_entry(spec, s.app.config)
        assert "; ".join(d["guards"]["input"]) == cmd_doctor.guard_text(entry["input"]) and "block" in "".join(d["guards"]["input"])
        public = await get(s, "/routes/detail?method=GET&path=/open")
        assert public["limits"]["auth"] is False and public["guards"] is None and public["limits"]["max_tokens"] is None
        assert [n["code"] for n in public["notes"]] == ["F801"]
        await get(s, "/routes/detail?method=GET&path=/nope", 404)


# ---------- prompts ----------

async def test_a_prompt_renders_like_in_a_handler_and_calls_no_model(root):
    async with Studio(root) as s:
        d = await post(s, "/prompts/render", {"ref": "support@v1", "values": {"name": "Ada", "topic": "<b>orders</b>"}})
        assert d["text"] == s.app.prompts.resolve("support@v1").render(name="Ada", topic="<b>orders</b>")
        assert d["model"] == "fast" and d["tokens"] > 0 and d["exact"] is False
        missing = await post(s, "/prompts/render", {"ref": "support@v1", "values": {"name": "Ada"}}, 422)
        assert "topic" in missing["error"]["message"]
        await post(s, "/prompts/render", {"ref": "support@v9", "values": {}}, 404)
    assert read_events(root) == []


# ---------- evals ----------

async def wait_for_job(s, state):
    for _ in range(500):
        job = (await get(s, "/evals/current"))["job"]
        if job["state"] == state:
            return job
        await asyncio.sleep(0.01)
    raise AssertionError(job)


def hold(s, name):
    """Make the model `name` wait until the returned event is set."""
    go, model = asyncio.Event(), s.app.registry.get(name)._models[0]

    async def stream(messages, **opts):
        await go.wait()
        yield Delta(text="word", finish_reason="stop", usage=Usage(1, 1))

    model.stream = stream
    return go


async def test_suites_and_the_plan_of_a_run(root):
    async with Studio(root) as s:
        suites = {x["name"]: x for x in (await get(s, "/evals/suites"))["suites"]}
        assert set(suites) == set(discover_suites(root)) and suites["bad"]["error"]
        assert suites["free"]["cases"] == 2 and suites["free"]["versions"] == ["support@v1"]
        free = await post(s, "/evals/plan", {"suite": "free", "repeats": 3})
        assert free["paid_calls"] == 0 and free["calls"][0]["calls"] == 6 and free["calls"][0]["model"] == "judge"
        paid = await post(s, "/evals/plan", {"suite": "paid", "repeats": 3, "baseline": "support@v1"})
        assert paid["paid_calls"] == 12 and paid["calls"][0]["hosted"] == ["cloud"]
        assert (await post(s, "/evals/plan", {"suite": "paid", "model": "mock"}))["paid_calls"] == 0
        await post(s, "/evals/plan", {"suite": "bad"}, 422)
        await post(s, "/evals/plan", {"suite": "../epigram"}, 422)
        route = await post(s, "/evals/plan", {"suite": "route"})
        assert route["paid_calls"] == 1 and "cloud" in route["calls"][0]["hosted"]  # the code may call any model


async def test_a_paid_run_needs_the_number_of_calls(root):
    async with Studio(root) as s:
        for body in ({}, {"confirm_calls": 1}):
            r = await post(s, "/evals/start", {"suite": "paid", **body}, 422)
            assert "confirm_calls" in r["error"]["message"]
        assert (await get(s, "/evals/current"))["job"] is None


async def test_a_run_writes_a_result_while_dev_runs(root):
    async with Studio(root) as s:
        await post(s, "/evals/start", {"suite": "free"}, 202)
        job = await wait_for_job(s, "done")
        assert job["done"] == job["total"] == job["cases"] == 2 and 0 <= job["passed"] <= 2
        assert (job["result"], job["min_score"], job["baseline"]) == ("pass", None, False)  # shown as "No bar set"
        run = (await get(s, f"/evals/run?file={job['file']}"))["run"]
        assert run["suite"] == "free" and run["candidate"]["model"] == "judge" and run["candidate"]["errors"] == 0
        assert [r["file"] for r in (await get(s, "/evals"))["runs"]] == [job["file"]]


async def test_one_eval_at_a_time_and_cancel_writes_nothing(root):
    async with Studio(root) as s:
        go = hold(s, "judge")
        await post(s, "/evals/start", {"suite": "free"}, 202)
        r = await post(s, "/evals/start", {"suite": "free"}, 409)
        assert r["error"]["code"] == "run_conflict"
        assert (await post(s, "/evals/cancel", {}))["job"]["state"] == "cancelled"
        assert (await get(s, "/evals"))["runs"] == []
        await post(s, "/evals/cancel", {}, 409)
        go.set()
        await post(s, "/evals/start", {"suite": "free"}, 202)  # the next one can start
        await wait_for_job(s, "done")


async def test_a_run_says_when_the_cost_limit_ended_it(root):
    async with Studio(root) as s:
        await post(s, "/evals/start", {"suite": "dear", "max_cost_usd": 0.0001}, 202)
        job = await wait_for_job(s, "done")
        assert job["capped"] is True and job["result"] == "fail" and job["cost_usd"] == 0


async def test_an_eval_ends_with_the_server(root):
    async with Studio(root) as s:
        hold(s, "judge")
        await post(s, "/evals/start", {"suite": "free"}, 202)
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("epigram-eval-")]


async def test_a_mock_run_of_a_route_leaves_the_served_models_alone(root):
    async with Studio(root) as s:
        before = {n: s.app.registry.get(n)._models[0] for n in s.app.config.models}
        await post(s, "/evals/start", {"suite": "route", "model": "mock"}, 202)
        job = await wait_for_job(s, "done")
        assert job["done"] == 1
        assert {n: s.app.registry.get(n)._models[0] for n in s.app.config.models} == before


# ---------- pages ----------

async def test_pages_ask_before_a_paid_run(root):
    async with Studio(root) as s:
        async def js(name):
            return (await s.client.get(f"/_epigram/pages/{name}.js")).text

        play, evals = await js("playground"), await js("evals")
        assert "export function openInPlayground(request)" in play and "differs from the original" in play
        assert "uses tokens" in play and "can start tools" in play
        fill = play[play.index("function fill("):play.index("function lookup(")]
        assert "send()" not in fill  # a prefilled request waits for the developer
        assert "confirm_calls = p.paid_calls" in evals and "This costs money" in evals
        for name in ("evals", "routes", "prompts", "playground"):
            text = await js(name)
            assert "Not built yet" not in text and "innerHTML" not in text and "fileLink" in text


def test_the_suites_of_this_file_are_valid_toml():
    for text in (SUITE % "judge", ROUTE_SUITE):
        assert tomllib.loads(text)["cases"]
