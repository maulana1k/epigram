"""Grok Build (formerly Cursor) and Codex agent kits."""

from __future__ import annotations

import hashlib
import json
import tomllib
from importlib import resources
from pathlib import Path

import pytest
from epigram.cli.main import main

KITS = Path(str(resources.files("epigram").joinpath("agentkit", "kits")))
RULE = ".cursor/rules/epigram.mdc"


def run(capsys, *argv: str) -> tuple[int, str]:
    capsys.readouterr()
    code = main(list(argv))
    return code, capsys.readouterr().out


def frontmatter(text: str) -> dict[str, str]:
    lines = text.split("\n")
    assert lines[0] == "---"
    end = lines.index("---", 1)
    out = {}
    for line in lines[1:end]:
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip()
    return out


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "epigram.toml").write_text("")
    monkeypatch.chdir(root)
    return root


def agent_init(capsys, agent: str) -> dict:
    code, out = run(capsys, "agent", "init", "--agent", agent, "--json")
    assert code == 0, out
    return json.loads(out)


def test_grok_init_writes_files_and_lock(capsys, project):
    data = agent_init(capsys, "grok")["data"]
    assert {RULE, ".cursor/mcp.json", ".cursor/hooks.json"} <= {f["path"] for f in data["files"]}
    mcp = json.loads((project / ".cursor/mcp.json").read_text())
    assert mcp["mcpServers"]["epigram"] == {"type": "stdio", "command": "epigram", "args": ["mcp"]}
    lock = json.loads((project / ".epigram/agent.lock").read_text())
    assert lock["agents"] == ["grok"] and RULE in lock["files"]


def test_cursor_alias_is_grok(capsys, project):
    data = agent_init(capsys, "cursor")["data"]
    assert data["agents"] == ["grok"]
    assert json.loads((project / ".epigram/agent.lock").read_text())["agents"] == ["grok"]
    assert (project / RULE).is_file()


def test_legacy_cursor_lock_migrates(capsys, project):
    agent_init(capsys, "grok")
    lock_path = project / ".epigram/agent.lock"
    lock = json.loads(lock_path.read_text())
    lock["agents"] = ["cursor"]
    lock_path.write_text(json.dumps(lock))
    code, out = run(capsys, "agent", "update", "--json")
    assert code == 0, out
    assert json.loads(out)["data"]["agents"] == ["grok"]
    assert json.loads(lock_path.read_text())["agents"] == ["grok"]
    code, out = run(capsys, "agent", "status", "--json")
    assert code == 0 and json.loads(out)["data"]["agents"] == ["grok"]


def test_codex_init(capsys, project):
    data = agent_init(capsys, "codex")["data"]
    assert ".codex/config.toml" in {f["path"] for f in data["files"]}
    cfg = tomllib.loads((project / ".codex/config.toml").read_text())
    assert cfg["mcp_servers"]["epigram"] == {"command": "epigram", "args": ["mcp"]}
    assert (project / "AGENTS.md").is_file()
    assert "codex" in json.loads((project / ".epigram/agent.lock").read_text())["agents"]


@pytest.mark.parametrize("name", ["grok", "cursor"])
def test_new_with_agent_grok(capsys, tmp_path, name):
    root = tmp_path / "app"
    code, out = run(capsys, "new", str(root), "--agent", name)
    assert code == 0, out
    assert (root / RULE).is_file() and (root / ".cursor/mcp.json").is_file() and (root / "AGENTS.md").is_file()
    assert json.loads((root / ".epigram/agent.lock").read_text())["agents"] == ["grok"]


def test_update_roundtrip_grok(capsys, project):
    agent_init(capsys, "grok")
    rule, mcp = project / RULE, project / ".cursor/mcp.json"
    kit_rule, kit_mcp = rule.read_text(), mcp.read_text()
    # Both untouched but the lock says they were something older: overwritten.
    lock_path = project / ".epigram/agent.lock"
    lock = json.loads(lock_path.read_text())
    rule.write_text("old kit version\n")
    lock["files"][RULE]["sha256"] = hashlib.sha256(b"old kit version\n").hexdigest()
    # Edited by hand (hash differs from lock): kept, with a .epigram-new next to it.
    mcp.write_text('{"mcpServers": {}}\n')
    lock_path.write_text(json.dumps(lock))
    code, out = run(capsys, "agent", "update", "--json")
    assert code == 0, out
    assert rule.read_text() == kit_rule
    assert mcp.read_text() == '{"mcpServers": {}}\n'
    assert (project / ".cursor/mcp.json.epigram-new").read_text() == kit_mcp
    assert not (project / f"{RULE}.epigram-new").exists()


def test_kit_files_valid():
    text = (KITS / "cursor/dot_cursor/rules/epigram.mdc").read_text()
    fm = frontmatter(text)
    assert fm["alwaysApply"] == "true" and fm["description"]
    assert "AGENTS.md" in text and "epigram check --full" in text and "epigram-data" in text
    mcp = json.loads((KITS / "cursor/dot_cursor/mcp.json").read_text())
    assert mcp == {"mcpServers": {"epigram": {"type": "stdio", "command": "epigram", "args": ["mcp"]}}}
    toml = (KITS / "codex/dot_codex/config.toml").read_text().replace("{{epigram_version}}", "0")
    assert tomllib.loads(toml)["mcp_servers"]["epigram"]["args"] == ["mcp"]


def test_hooks_json_matches_documented_schema():
    # Expected schema: version 1, hooks per event, `command` required. Source unverified: the earlier citation of a
    # Grok Build docs page for this schema was never checked, so this test pins epigram's own kit format only.
    hooks = json.loads((KITS / "cursor/dot_cursor/hooks.json").read_text())
    assert hooks["version"] == 1 and set(hooks["hooks"]) == {"sessionStart", "afterFileEdit", "stop"}
    for defs in hooks["hooks"].values():
        for d in defs:
            assert isinstance(d["command"], str) and d["command"].startswith(("epigram check --hook ", "epigram agent brief --hook"))
            assert isinstance(d["timeout"], int)
    assert hooks["hooks"]["afterFileEdit"][0]["command"] == "epigram check --hook post"
    assert hooks["hooks"]["stop"][0]["command"] == "epigram check --hook stop"
    assert hooks["hooks"]["stop"][0]["loop_limit"] == 1
