"""Prompt registry through the real app, real SQLite and real event logs.

Prompt files are invented text; no personal data.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
from _harness import BASE_TOML, chat_body, parse_sse, read_events, write_app
from epigram import Epigram
from epigram.conventions.prompts import PromptRegistry, discover_prompts, load_prompt
from epigram.errors import StartupError
from epigram.prompts import Prompt
from epigram.runtime.auth import create_key
from starlette.testclient import TestClient

SUPPORT_V1 = "Answer briefly.\n"
SUPPORT_V3 = """+++
description = "Support answers"
variables = ["product", "question"]
model = "fast"
+++
You support {{ product }}. Keep {{{{ braces }} literal.
Question: {{question}}
"""

ROUTE = """
from epigram import Chat, Context, Message, chat, stream
from app.services.seen import SEEN


@chat(model="fast", prompt="{ref}")
async def post(req: Chat, ctx: Context) -> stream[str]:
    p = ctx.prompt()
    SEEN.append(p.ref)
    SEEN.append(ctx.prompt("support").ref)
    SEEN.append(ctx.feedback_url)
    text = p.render(product="Widget", question=req.last_user_text)
    return ctx.model.stream([Message(role="system", content=text), *req.messages])
"""

CACHED_ROUTE = """
from epigram import Chat, Context, cache, chat, stream
from app.services.seen import SEEN


@chat(model="fast", prompt="{ref}")
@cache(ttl="1h")
async def post(req: Chat, ctx: Context) -> stream[str]:
    SEEN.append(ctx.prompt().ref)
    return ctx.model.stream(req.messages)
"""


def project(tmp_path: Path, route: str, prompts: dict[str, str], ref: str = "support@v3") -> Path:
    files = {"app/services/seen.py": "SEEN: list[str] = []\n", "app/routes/chat.py": route.replace("{ref}", ref)}
    files.update({f"prompts/{k}": v for k, v in prompts.items()})
    return write_app(tmp_path / "proj", BASE_TOML, files)


def seen() -> list[str]:
    return sys.modules["app.services.seen"].SEEN


def auth(client: TestClient, app: Epigram) -> dict[str, str]:
    raw, _ = client.portal.call(create_key, app.store, "acme", "api", "default")
    return {"Authorization": f"Bearer {raw}"}


def rows(root: Path) -> list[tuple]:
    con = sqlite3.connect(root / "epigram-data" / "metadata.db")
    try:
        return con.execute("SELECT name, version, sha256 FROM prompt_versions ORDER BY name, version").fetchall()
    finally:
        con.close()


# ------------------------------------------------------------------ files and rendering


def test_render_and_ref(tmp_path):
    root = project(tmp_path, ROUTE, {"support.v3.md": SUPPORT_V3, "support.v1.md": SUPPORT_V1})
    reg = discover_prompts(root)
    p = reg.get("support", "v3")
    assert isinstance(p, Prompt) and p.ref == "support@v3" and p.name == "support" and p.version == "v3"
    assert p.variables == ("product", "question") and p.description == "Support answers" and p.model == "fast"
    assert len(p.sha256) == 64 and p.text.startswith("You support")
    out = p.render(product="Widget", question="{{ product }} 42")
    # values are plain text (never rendered again); {{{{ is a literal {{
    assert out == "You support Widget. Keep {{ braces }} literal.\nQuestion: {{ product }} 42\n"
    assert p.render(product=1, question=2.5).endswith("Question: 2.5\n")
    assert reg.get("support").version == "v3"  # None: the highest version
    assert reg.resolve("support@v1").text == SUPPORT_V1 and reg.get("support", "v1").variables == ()
    assert [x.ref for x in reg] == ["support@v1", "support@v3"] and len(reg) == 2


def test_missing_variable_error(tmp_path):
    root = project(tmp_path, ROUTE, {"support.v3.md": SUPPORT_V3})
    p = discover_prompts(root).get("support", "v3")
    with pytest.raises(ValueError, match="missing question"):
        p.render(product="Widget")
    with pytest.raises(ValueError, match="undeclared extra"):
        p.render(product="Widget", question="q", extra="x")
    with pytest.raises(TypeError, match="must be str, int or float"):
        p.render(product=["Widget"], question="q")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("name", "text", "match"),
    [
        ("Support.v1.md", "x", "file names"),
        ("support.v01.md", "x", "file names"),
        ("support.v0.md", "x", "file names"),
        ("support.latest.md", "x", "file names"),
        ("support.v1.md", "Hi {{ who }}", "undeclared variable"),
        ("support.v1.md", '+++\nvariables = ["who", "other"]\n+++\nHi {{ who }}', "unused variable"),
        ("support.v1.md", "+++\nvariables = [\n+++\nHi", "not valid TOML"),
        ("support.v1.md", '+++\ntitle = "x"\n+++\nHi', "unknown front matter"),
        ("support.v1.md", "+++\ndescription = 'x'\nHi", "no closing"),
        ("support.v1.md", "Hi {{ who", "must open a placeholder"),
    ],
)
def test_f210_bad_prompt_file(tmp_path, name, text, match):
    d = tmp_path / "prompts"
    d.mkdir()
    (d / name).write_text(text, encoding="utf-8")
    with pytest.raises(StartupError, match=match) as exc:
        load_prompt(d / name, tmp_path)
    assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F210"
    assert exc.value.diagnostic.file == f"prompts/{name}"


def test_f210_refuses_startup(tmp_path):
    root = project(tmp_path, ROUTE, {"support.v3.md": "Hi {{ who }}"})
    with pytest.raises(StartupError) as exc:
        Epigram(root, profile="test").asgi()
    assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F210"


# ------------------------------------------------------------------ route prompt= and ctx.prompt


@pytest.mark.parametrize("ref", ["support@v9", "other@v1", "support@latest", "support", "support@3", "support@v0"])
def test_route_prompt_resolves_f408(tmp_path, ref):
    root = project(tmp_path, ROUTE, {"support.v3.md": SUPPORT_V3}, ref=ref)
    with pytest.raises(StartupError) as exc:
        Epigram(root, profile="test").asgi()
    d = exc.value.diagnostic
    assert d is not None and d.code == "F408" and d.file == "app/routes/chat.py" and repr(ref) in d.message


def test_route_prompt_resolves(tmp_path):
    root = project(tmp_path, ROUTE, {"support.v3.md": SUPPORT_V3, "support.v4.md": SUPPORT_V1})
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as c:
        r = c.post("/chat", json=chat_body("where is my order"), headers=auth(c, app))
    assert r.status_code == 200
    request_id = r.headers["x-request-id"]
    # ctx.prompt(): the route's version; ctx.prompt(name): the highest version; ctx.feedback_url: the feedback path
    assert seen() == ["support@v3", "support@v4", f"/feedback/{request_id}"]
    assert [e for e, _ in parse_sse(r.text)][-1] == "done"


def test_ctx_prompt_errors():
    from epigram.context import Context

    ctx = Context("r1", None, None, None, {}, prompts=PromptRegistry())  # type: ignore[arg-type]
    with pytest.raises(LookupError, match="sets no prompt"):
        ctx.prompt()
    with pytest.raises(LookupError, match="unknown prompt"):
        ctx.prompt("support")


# ------------------------------------------------------------------ recording (migration 0006, F211)


def test_versions_recorded(tmp_path):
    root = project(tmp_path, ROUTE, {"support.v3.md": SUPPORT_V3, "support.v1.md": SUPPORT_V1})
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()):
        pass
    got = rows(root)
    assert [(n, v) for n, v, _ in got] == [("support", "v1"), ("support", "v3")]
    assert got[1][2] == app.prompts.get("support", "v3").sha256


def test_f211_changed_version(tmp_path, caplog):
    root = project(tmp_path, ROUTE, {"support.v3.md": SUPPORT_V3})
    with TestClient(Epigram(root, profile="test").asgi()):
        pass
    recorded = rows(root)
    (root / "prompts" / "support.v3.md").write_text(SUPPORT_V3.replace("briefly", "at length") + "More.\n",
                                                    encoding="utf-8")
    with pytest.raises(StartupError) as exc, TestClient(Epigram(root, profile="test").asgi()):
        pass
    d = exc.value.diagnostic
    assert d is not None and d.code == "F211" and d.severity == "error" and d.file == "prompts/support.v3.md"
    # dev profile: a warning, and the recorded hash is kept
    caplog.set_level(logging.WARNING, logger="epigram.app")
    with TestClient(Epigram(root, profile="dev").asgi()):
        pass
    assert any("F211" in m.getMessage() and "support@v3" in m.getMessage() for m in caplog.records)
    assert rows(root) == recorded
    # a new version is the fix
    (root / "prompts" / "support.v3.md").write_text(SUPPORT_V3, encoding="utf-8")
    (root / "prompts" / "support.v4.md").write_text(SUPPORT_V3 + "More.\n", encoding="utf-8")
    with TestClient(Epigram(root, profile="test").asgi()):
        pass
    assert [v for _, v, _ in rows(root)] == ["v3", "v4"]


# ------------------------------------------------------------------ record and cache key


def test_record_carries_prompt(tmp_path):
    root = project(tmp_path, ROUTE, {"support.v3.md": SUPPORT_V3})
    files = {"app/routes/plain_chat.py": "from epigram import Chat, Context, chat, stream\n\n\n"
                                         "@chat(model=\"fast\")\nasync def post(req: Chat, ctx: Context) -> "
                                         "stream[str]:\n    return ctx.model.stream(req.messages)\n"}
    write_app(root, BASE_TOML, files)
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as c:
        h = auth(c, app)
        assert c.post("/chat", json=chat_body("q"), headers=h).status_code == 200
        assert c.post("/plain_chat", json=chat_body("q"), headers=h).status_code == 200
    recs = {r["route"]: r for r in read_events(root)}
    assert recs["/chat"]["prompt"] == "support@v3"
    assert "prompt" not in recs["/plain_chat"]  # only routes with prompt= carry the field


def test_cache_key_includes_prompt(tmp_path):
    root = project(tmp_path, CACHED_ROUTE, {"support.v3.md": SUPPORT_V3, "support.v4.md": SUPPORT_V1})

    def run(ref: str | None = None, *, text: str | None = None) -> list[str | None]:
        if ref is not None:
            (root / "app/routes/chat.py").write_text(CACHED_ROUTE.replace("{ref}", ref), encoding="utf-8")
            shutil.rmtree(root / "app/routes/__pycache__", ignore_errors=True)  # same size and mtime second
        if text is not None:
            (root / "prompts" / "support.v4.md").write_text(text, encoding="utf-8")
        app = Epigram(root, profile="dev")  # dev: a changed file is F211 as a warning, so the hash case can run
        with TestClient(app.asgi()) as c:
            h = auth(c, app)
            c.post("/chat", json=chat_body("same question"), headers=h)
        return [r.get("cache") for r in read_events(root) if r["route"] == "/chat"]

    assert run("support@v3") == ["miss"]
    assert run("support@v3") == ["miss", "exact"]  # same prompt version: a hit across restarts
    assert run("support@v4")[-1] == "miss"  # another version: another key
    assert run("support@v4")[-1] == "exact"
    assert run(text=SUPPORT_V1 + "changed\n")[-1] == "miss"  # same reference, changed file (dev only): a miss
    assert seen() == ["support@v4"]  # this run's handler call (modules reload per app)
