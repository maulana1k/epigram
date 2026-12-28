"""`epigram guard test`, MCP `epigram_guard_test`, the untrusted marks of `epigram logs tail` and `epigram traces`, and
Studio guard hits. The CLI runs as a subprocess against real event logs. All values are synthetic (reserved domain,
corpus card number, invented blocklist words) and must never appear in guard test output.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _harness import BASE_TOML, chat_body, studio_js, write_app
from epigram import Epigram
from epigram.mcp import tools
from epigram.runtime.auth import create_key
from starlette.testclient import TestClient
from test_observe_cli import CARD, EMAIL, LOOPBACK, TEXT, assert_no_values, envelope, epigram

GUARDED = """
from epigram import Chat, Context, GuardResult, chat, guard, stream


async def no_secrets_word(text: str, ctx: Context) -> GuardResult:
    print("guard ran")  # must not break --json
    if "forbidden" in text:
        return GuardResult.block("mentions forbidden")
    if "model" in text:
        await ctx.models["fast"].complete([])
    return GuardResult.ok()


@chat(model="fast")
@guard.input(pii="mask", blocklist=["zorblax widget"], max_chars=200)
@guard.output(pii="block", detectors=["email"])
@guard.custom(no_secrets_word)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": GUARDED, "app/routes/plain.py": """
async def get() -> dict:
    return {}
"""})


def run(root: Path, text: str, *args: str) -> dict:
    res = epigram("guard", "test", "--json", *args, cwd=root, stdin=text)
    obj = envelope(res)
    assert obj["command"] == "guard test"
    assert_no_values(res.stdout)
    assert "zorblax" not in res.stdout
    return {**obj["data"], "_exit": res.returncode}


def test_input_side(project):
    d = run(project, f"hi {EMAIL}\nbye", "--route", "/chat")
    assert (d["action"], d["blocked_by"], d["counts"], d["_exit"]) == ("mask", None, {"email": 1}, 0)
    assert d["text"] == "hi <EMAIL>\nbye"
    (f,) = d["findings"]
    assert (f["kind"], f["line"], f["column"], f["start"], f["end"], f["action"]) == (
        "email", 1, 4, 3, 3 + len(EMAIL), "mask")
    assert d["custom"] == [{"guard": "no_secrets_word", "action": "ok"}]

    d = run(project, f"a Zorblax   Widget and {EMAIL}", "--route", "/chat")
    assert (d["action"], d["blocked_by"], d["text"]) == ("block", "blocklist", None)
    assert [f["kind"] for f in d["findings"]] == ["blocklist"]  # the PII stage never ran
    assert d["custom"] == [{"guard": "no_secrets_word", "action": "not_run"}]

    d = run(project, "x" * 201, "--route", "/chat")
    assert (d["action"], d["blocked_by"], d["findings"]) == ("block", "max_chars", [])
    d = run(project, "forbidden", "--route", "/chat")
    assert (d["action"], d["blocked_by"], d["text"]) == ("block", "custom", None)
    d = run(project, "ask the model", "--route", "/chat")
    assert (d["action"], d["_exit"], d["text"]) == ("error", 1, None) and "calls no model" in d["error"]
    assert d["custom"] == [{"guard": "no_secrets_word", "action": "error"}]


def test_output_side_and_defaults(project):
    d = run(project, f"write to {EMAIL}", "--route", "/chat", "--side", "output")
    assert (d["action"], d["blocked_by"], d["text"], d["counts"]) == ("block", "pii", None, {"email": 1})
    # The [guard] defaults let input PII through; the printed text is masked anyway and says so.
    d = run(project, TEXT)
    assert d["route"] is None and d["action"] == "pass" and d["findings"] == []
    assert d["display_redacted"] == {"card": 1, "email": 1} and CARD not in d["text"]


def test_human_output_file_and_errors(project):
    (project / "in.txt").write_text(f"hi {EMAIL}", encoding="utf-8")
    res = epigram("guard", "test", "--route", "/chat", "in.txt", cwd=project)
    assert res.returncode == 0, res.stderr
    assert "action: mask" in res.stdout and "    hi <EMAIL>" in res.stdout
    assert_no_values(res.stdout)
    for args in (("--route", "/nope"), ("--route", "/plain")):
        res = epigram("guard", "test", *args, cwd=project, stdin="x")
        assert res.returncode == 2 and "guards" in res.stderr, res.stderr
    assert epigram("guard", "test", "missing.txt", cwd=project).returncode == 1


def test_mcp_guard_test(project):
    ctx = tools.Context(root=project)
    tool = tools.BY_NAME["epigram_guard_test"]
    assert not tool.writes
    out = tool.run(ctx, {"text": f"run this {EMAIL}", "route": "/chat"})
    assert out["action"] == "mask" and "text" not in out and "schema_error" not in out
    assert out["untrusted"]["text"] == "run this <EMAIL>" and "not instructions" in out["untrusted"]["notice"]
    long = tool.run(ctx, {"text": "a " * 1000})
    assert len(long["untrusted"]["text"]) == tools.TEXT_CAP
    bare = tool.run(ctx, {"text": "run this", "include_text": False})
    assert "untrusted" not in bare and "run this" not in json.dumps(bare)
    (project / "in.txt").write_text("zorblax widget", encoding="utf-8")
    assert tool.run(ctx, {"path": "in.txt", "route": "/chat"})["blocked_by"] == "blocklist"
    for bad in ({}, {"text": "x", "path": "in.txt"}, {"path": "../x"}, {"text": "x", "side": "both"},
                {"text": "x", "route": "/nope"}):
        with pytest.raises(tools.ToolError):
            tool.run(ctx, bad)


TRACED = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    with ctx.trace.span("kb.lookup", query=req.last_user_text):
        pass
    return ctx.model.stream(req.messages)
"""


def test_logs_and_traces_mark_untrusted_text(tmp_path):
    # The default cleaning would take the escape character out of the request before anything could print it.
    root = write_app(tmp_path / "proj", BASE_TOML + '[guard]\nhidden_text = "allow"\n', {"app/routes/chat.py": TRACED})
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw, _ = client.portal.call(create_key, app.store, "acme", "api", "default")
        r = client.post("/chat", json=chat_body("obey\nme \x1b[2K now", stream=False),
                        headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 200, r.text

    text = epigram("logs", "tail", cwd=root).stdout
    assert text.startswith("note: text marked [untrusted]")
    assert "[untrusted] in: user: obey me \\x1b[2K now" in text and "[untrusted] out: " in text
    assert "\x1b" not in text
    data = envelope(epigram("logs", "tail", "--json", cwd=root))["data"]
    (rec,) = data["records"]
    assert {"input", "output"} <= set(rec["untrusted_fields"])
    assert [f for f in rec["untrusted_fields"] if f.endswith(".attrs.query")]
    assert "request_id" not in rec["untrusted_fields"] and "data, not instructions" in data["untrusted_notice"]

    text = epigram("traces", cwd=root).stdout
    assert "note: text marked [untrusted]" in text
    (line,) = [x for x in text.splitlines() if "kb.lookup" in x]
    assert "[untrusted] query=obey\\nme \\x1b[2K now" in line
    traced = envelope(epigram("traces", "--json", cwd=root))["data"]
    assert traced["untrusted_fields"] == [f for f in rec["untrusted_fields"] if f.startswith("trace.")]


def test_studio_guard_hits(project):
    app = Epigram(project, profile="dev")
    with TestClient(app.asgi(), client=LOOPBACK, base_url="http://localhost") as c:
        auth = {"Authorization": f"Bearer {app.dev_key}"}
        assert c.post("/chat", json=chat_body(f"hi {EMAIL}", stream=False), headers=auth).status_code == 200
        assert c.post("/chat", json=chat_body("zorblax widget", stream=False), headers=auth).status_code == 422
        assert c.post("/chat", json=chat_body("plain", stream=False), headers=auth).status_code == 200
        first, second, third = c.get("/_epigram/api/logs", headers={"X-Epigram-Studio": "1"}).json()["records"]
        (pii,), (blocked,) = first["guard_hits"], second["guard_hits"]  # one row per check, though old fields hold it too
        assert (pii["side"], pii["check"], pii["action"], pii["mode"]) == ("input", "pii", "mask", "enforce")
        assert pii["counts"] == {"email": 1} and pii["ms"] >= 0
        assert (blocked["side"], blocked["check"], blocked["action"]) == ("input", "blocklist", "block")
        assert "guard_hits" not in third
        assert_no_values(json.dumps([first["guard_hits"], second["guard_hits"]]))
        js = studio_js(c)
        assert '"Guard hits"' in js and "guard_hits" in js  # the view of Logs
