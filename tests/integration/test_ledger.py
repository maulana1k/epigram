"""Risk ledger, `epigram check --owned`, Studio Owned page, OpenAPI security for unsafe_public routes."""

from __future__ import annotations

import json
from pathlib import Path

from _harness import BASE_TOML, CHAT_ROUTE, write_app
from epigram import ledger as ledger_mod
from epigram.agentkit import manager
from epigram.check.engine import run_check
from epigram.cli.main import main
from epigram.openapi import openapi_document

TOML = BASE_TOML + """
[providers.vllm]
base_url = "http://localhost:8000/v1"

[check]
disable = ["F503"]
"""

UNSAFE_ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast", unsafe_public=True)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

MAIN = """
from epigram import Epigram


async def ping(request):
    return {"ok": True}


def install(app: Epigram) -> None:
    app.add_route("/ping", ping, methods=["GET"])
"""

LOOPBACK = ("127.0.0.1", 50000)


def make_owned_project(tmp_path: Path) -> Path:
    root = write_app(tmp_path / "proj", TOML, {"app/routes/chat.py": UNSAFE_ROUTE, "app/extra.py": MAIN})
    manager.sync(root, add_agents=["claude"], template="chat", project="proj")
    skill = root / ".claude/skills/epigram-route/SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "\nOur team rule.\n", encoding="utf-8")
    return root


def kinds(entries):
    return sorted(e["kind"] for e in entries)


def test_each_kind_detected(tmp_path):
    root = make_owned_project(tmp_path)
    result = run_check(root)
    entries = result.index.extra["ledger"]
    assert kinds(entries) == ["add_route", "custom_provider", "disabled_rule", "ejected_file", "unsafe_option"]
    by = {e["kind"]: e for e in entries}
    assert by["add_route"]["where"] == "app/extra.py:10"
    assert "file-based route discovery" in by["add_route"]["bypasses"]
    assert any("OpenAPI typing" in b for b in by["add_route"]["bypasses"])  # `ping` has no annotations
    assert by["custom_provider"]["where"].startswith("epigram.toml:")
    assert by["unsafe_option"]["where"].startswith("app/routes/chat.py:") and by["unsafe_option"]["bypasses"] == ["auth"]
    assert by["disabled_rule"]["bypasses"][0].startswith("F503")
    assert by["ejected_file"]["where"] == ".claude/skills/epigram-route/SKILL.md:1"
    assert all(e["since"] for e in entries)
    f701 = [d for d in result.diagnostics if d.code == "F701"]
    assert len(f701) == 5 and all(d.severity == "info" for d in f701)
    assert (root / ".epigram/ledger.json").exists()


def test_since_preserved_across_runs(tmp_path):
    root = make_owned_project(tmp_path)
    run_check(root)
    path = root / ".epigram/ledger.json"
    data = json.loads(path.read_text())
    for e in data["entries"]:
        e["since"] = "0.0.1"
    path.write_text(json.dumps(data))
    # a line moves: the entry keeps its `since`; a new entry gets the current version
    extra = root / "app/extra.py"
    extra.write_text("\n\n" + extra.read_text(), encoding="utf-8")
    (root / "epigram.toml").write_text(TOML + '\n[providers.other]\nbase_url = "http://localhost:9/v1"\n', encoding="utf-8")
    entries = run_check(root).index.extra["ledger"]
    since = {(e["kind"], e["where"]): e["since"] for e in entries}
    assert since[("add_route", "app/extra.py:12")] == "0.0.1"
    new = [e for e in entries if e["kind"] == "custom_provider" and "other" in e["bypasses"][0]]
    assert new and new[0]["since"] == ledger_mod.__version__


def test_ledger_json_deterministic(tmp_path):
    root = make_owned_project(tmp_path)
    run_check(root)
    first = (root / ".epigram/ledger.json").read_bytes()
    run_check(root)
    assert (root / ".epigram/ledger.json").read_bytes() == first
    data = json.loads(first)
    assert data["schema"] == "epigram.ledger/1"
    keys = [(e["kind"], e["where"]) for e in data["entries"]]
    assert keys == sorted(keys)
    assert all(set(e) == {"kind", "where", "bypasses", "since"} for e in data["entries"])


def test_check_owned_cli(tmp_path, capsys):
    root = make_owned_project(tmp_path)
    assert main(["check", "--owned", "--json", "--root", str(root)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert kinds(out["data"]["ledger"]) == kinds(run_check(root).index.extra["ledger"])


def test_openapi_public_route_no_security(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": UNSAFE_ROUTE, "app/routes/safe.py": CHAT_ROUTE})
    doc = openapi_document(root)
    assert doc["paths"]["/chat"]["post"]["security"] == []
    assert doc["paths"]["/safe"]["post"]["security"] == [{"bearer": []}]
