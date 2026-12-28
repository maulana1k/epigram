import builtins
import json

import pytest
from epigram import agentkit
from epigram._version import __version__
from epigram.agentkit_blocks import parse_blocks
from epigram.cli import cmd_new
from epigram.cli.main import main

MCP = {"mcpServers": {"epigram": {"command": "epigram", "args": ["mcp"]}}}


def _new(tmp_path, *extra):
    dest = tmp_path / "proj"
    assert main(["new", str(dest), *extra]) == 0
    return dest


def _lock(dest):
    return json.loads((dest / ".epigram" / "agent.lock").read_text())


def _run(capsys, *argv):
    capsys.readouterr()
    code = main(["--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_init_writes_lock(tmp_path, capsys):
    dest = _new(tmp_path, "--agent", "none")
    assert _lock(dest)["agents"] == []
    code, out = _run(capsys, "agent", "init", "--agent", "claude", "--root", str(dest))
    assert code == 0 and out["command"] == "agent init"
    lock = _lock(dest)
    assert lock["schema"] == "epigram.agent-lock/1" and lock["epigram"] == __version__
    assert lock["agents"] == ["claude"]
    assert json.loads((dest / ".mcp.json").read_text()) == MCP
    claude = (dest / "CLAUDE.md").read_text()
    assert claude.startswith("@AGENTS.md\n") and list(parse_blocks(claude)) == ["claude"]
    assert lock["files"][".mcp.json"]["kind"] == "file"
    assert lock["files"]["CLAUDE.md#claude"] == {
        "sha256": lock["files"]["CLAUDE.md#claude"]["sha256"],
        "kind": "block",
        "block": "claude",
    }
    assert "AGENTS.md#layout" in lock["files"] and "AGENTS.md#lookup" in lock["files"]


def test_update_overwrites_untouched(tmp_path, capsys, monkeypatch):
    dest = _new(tmp_path, "--agent", "claude")
    (dest / ".mcp.json").write_text("{}\n")
    lock = _lock(dest)
    lock["files"][".mcp.json"]["sha256"] = agentkit.manager.sha256("{}\n")
    lock["epigram"] = "0.0.1"
    (dest / ".epigram" / "agent.lock").write_text(json.dumps(lock))
    code, out = _run(capsys, "agent", "update", "--root", str(dest))
    assert code == 0 and out["diagnostics"] == []
    assert json.loads((dest / ".mcp.json").read_text()) == MCP
    assert _lock(dest)["epigram"] == __version__
    assert not list(dest.rglob("*.epigram-new"))


def test_update_preserves_edited_writes_epigram_new(tmp_path, capsys):
    dest = _new(tmp_path, "--agent", "claude")
    (dest / ".mcp.json").write_text('{"mcpServers": {}}\n')
    code, out = _run(capsys, "agent", "update", "--root", str(dest))
    assert code == 0
    assert [d["code"] for d in out["diagnostics"]] == ["F702"]
    assert (dest / ".mcp.json").read_text() == '{"mcpServers": {}}\n'
    assert json.loads((dest / ".mcp.json.epigram-new").read_text()) == MCP
    assert ".mcp.json.epigram-new" in out["data"]["epigram_new"]
    # a missing managed file is recreated
    (dest / "CLAUDE.md").unlink()
    _run(capsys, "agent", "update", "--root", str(dest))
    assert "@AGENTS.md" in (dest / "CLAUDE.md").read_text()


def test_blocks_update_in_place(tmp_path, capsys):
    dest = _new(tmp_path, "--agent", "claude", "--template", "minimal")
    agents = dest / "AGENTS.md"
    text = agents.read_text()
    old = parse_blocks(text)["conventions"].body
    agents.write_text(text.replace(old, "STALE").replace("## Team notes", "## Team notes\n\nmy own rule"))
    lock = _lock(dest)
    lock["files"]["AGENTS.md#conventions"]["sha256"] = agentkit.manager.sha256("STALE")
    (dest / ".epigram" / "agent.lock").write_text(json.dumps(lock))
    claude = dest / "CLAUDE.md"
    claude.write_text(claude.read_text() + "\nteam line\n")
    # a hand-edited block is kept and reported
    block = parse_blocks(agents.read_text())["layout"].body
    agents.write_text(agents.read_text().replace(block, block + "\nmy edit"))
    code, out = _run(capsys, "agent", "update", "--root", str(dest))
    assert code == 0
    new = agents.read_text()
    assert parse_blocks(new)["conventions"].body == old
    assert "my own rule" in new
    assert "my edit" in parse_blocks(new)["layout"].body
    assert [d["code"] for d in out["diagnostics"]] == ["F702"]
    epigram_new = (dest / "AGENTS.md.epigram-new").read_text()
    assert "my edit" not in epigram_new and "my own rule" in epigram_new
    assert claude.read_text().endswith("team line\n")


def test_new_with_agent_none(tmp_path):
    dest = _new(tmp_path, "--agent", "none")
    assert not (dest / "CLAUDE.md").exists() and not (dest / ".mcp.json").exists()
    lock = _lock(dest)
    assert lock["agents"] == []
    assert sorted(lock["files"]) == sorted(f"AGENTS.md#{b}" for b in parse_blocks((dest / "AGENTS.md").read_text()))


def test_status_reports_f703(tmp_path, capsys):
    dest = _new(tmp_path, "--agent", "claude")
    code, out = _run(capsys, "agent", "status", "--root", str(dest))
    assert code == 0 and out["diagnostics"] == []
    assert out["data"]["agents"] == ["claude"]
    assert {f["state"] for f in out["data"]["files"]} == {"ok"}
    lock = _lock(dest)
    lock["epigram"] = "0.0.1"
    (dest / ".epigram" / "agent.lock").write_text(json.dumps(lock))
    (dest / ".mcp.json").write_text("{}\n")
    code, out = _run(capsys, "agent", "status", "--root", str(dest))
    assert sorted(d["code"] for d in out["diagnostics"]) == ["F702", "F703"]


def test_new_agent_default_non_tty(tmp_path, monkeypatch):
    monkeypatch.setattr(cmd_new, "_is_tty", lambda: False)
    monkeypatch.setattr(builtins, "input", lambda *a: pytest.fail("must not prompt"))
    dest = _new(tmp_path)
    assert _lock(dest)["agents"] == [] and not (dest / "CLAUDE.md").exists()


@pytest.mark.parametrize(("answer", "agents"), [("", ["claude"]), ("none", [])])
def test_new_agent_prompts_on_tty(tmp_path, monkeypatch, answer, agents):
    monkeypatch.setattr(cmd_new, "_is_tty", lambda: True)
    monkeypatch.setattr(agentkit, "installed_agents", list)
    monkeypatch.setattr(builtins, "input", lambda *a: answer)
    dest = _new(tmp_path)
    assert _lock(dest)["agents"] == agents


def test_unavailable_kit_exits_2(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("epigram.agentkit.manager.available_agents", lambda: ["claude"])
    monkeypatch.setattr("epigram.agentkit.available_agents", lambda: ["claude"])
    assert main(["new", str(tmp_path / "p"), "--agent", "cursor"]) == 2
    assert "not available yet in this build" in capsys.readouterr().err
    assert not (tmp_path / "p").exists()
    dest = _new(tmp_path, "--agent", "none")
    assert main(["agent", "init", "--agent", "codex", "--root", str(dest)]) == 2


def test_lock_records_template(tmp_path, capsys):
    for template in ("minimal", "local"):
        dest = tmp_path / template
        assert main(["new", str(dest), "--template", template, "--agent", "none"]) == 0
        assert _lock(dest)["template"] == template
        code, _ = _run(capsys, "agent", "init", "--agent", "claude", "--root", str(dest))
        assert code == 0 and _lock(dest)["template"] == template
        code, _ = _run(capsys, "agent", "update", "--root", str(dest))
        assert code == 0 and _lock(dest)["template"] == template
    dest = _new(tmp_path, "--agent", "claude")
    assert _lock(dest)["template"] == "chat"


def test_update_legacy_lock_gains_template(tmp_path, capsys):
    dest = _new(tmp_path, "--agent", "claude", "--template", "minimal")
    lock = _lock(dest)
    del lock["template"]
    (dest / ".epigram" / "agent.lock").write_text(json.dumps(lock))
    code, out = _run(capsys, "agent", "update", "--root", str(dest))
    assert code == 0 and out["diagnostics"] == []
    assert _lock(dest)["template"] == "minimal"
