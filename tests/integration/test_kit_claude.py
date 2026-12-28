"""Claude Code kit content.

Checks the kit files as shipped (frontmatter, settings shape, shared verify step) and as written into a fresh
`epigram new --agent claude` project (lock entries, the PostToolUse hook command).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from importlib import resources
from pathlib import Path

from epigram.cli.main import main

EPIGRAM = str(Path(sys.executable).parent / "epigram")
KIT = Path(str(resources.files("epigram").joinpath("agentkit", "kits", "claude")))
SKILLS = ("epigram-route", "epigram-model", "epigram-service", "epigram-debug", "epigram-plan", "epigram-build", "epigram-review",
          "epigram-ship", "epigram-observe", "epigram-predict", "epigram-job",
          "epigram-guard", "epigram-eval")
AGENTS = ("epigram-implementer", "epigram-reviewer")
MCP_READ_TOOLS = ("epigram_check", "epigram_api", "epigram_docs_search", "epigram_docs_read", "epigram_routes",
                  "epigram_config_schema", "epigram_logs", "epigram_traces",
                  "epigram_pii_scan", "epigram_models", "epigram_jobs", "epigram_guard_test",  # every tool except epigram_generate
                  "epigram_prompts", "epigram_eval_results", "epigram_feedback_stats")
MCP_TOOLS = (*MCP_READ_TOOLS, "epigram_generate")
BUILTIN_TOOLS = {"Read", "Edit", "Write", "Bash", "Grep", "Glob"}

LOOKUP = """
## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.
"""
VERIFY = """
## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
"""

HOOKS = {
    "SessionStart": [{"hooks": [{"type": "command",
                                 "command": 'epigram agent brief --root "$CLAUDE_PROJECT_DIR" --hook', "timeout": 60}]}],
    "PostToolUse": [
        {
            "matcher": "Edit|Write|MultiEdit",
            "hooks": [{"type": "command", "command": 'epigram check --root "$CLAUDE_PROJECT_DIR" --hook post',
                       "timeout": 60}],
        }
    ],
    "Stop": [{"hooks": [{"type": "command", "command": 'epigram check --root "$CLAUDE_PROJECT_DIR" --hook stop',
                         "timeout": 300}]}],
}
# Exact forms for the commands that read or run project code: a `*` matches any text, spaces included
# (https://code.claude.com/docs/en/permissions#wildcard-patterns), so `epigram check:*` would also allow
# `epigram check --root /elsewhere --full`. Scoped checks go through the epigram_check MCP tool, which validates paths.
ALLOW = {
    "Bash(epigram check)",
    "Bash(epigram check --full)",
    "Bash(epigram check --json)",
    "Bash(epigram check --full --json)",
    "Bash(epigram check --owned)",
    "Bash(epigram agent brief)",  # reads the project like `epigram check`; no --root, no --hook
    "Bash(epigram agent status)",
    "Bash(epigram test)",
    "Bash(epigram test -q)",
    "Bash(epigram test -x)",
    "Bash(epigram api:*)",
    "Bash(epigram docs:*)",
    "Bash(epigram routes)",
    "Bash(epigram routes --json)",
    "Bash(epigram generate route * --dry-run)",  # --dry-run is a subcommand option
    "Bash(epigram generate predict * --dry-run)",
    "Bash(epigram generate job * --dry-run)",
    "Bash(epigram generate service * --dry-run)",
    "Bash(epigram traces)",  # read-only M4 commands; a request id goes through the epigram_traces MCP tool
    "Bash(epigram traces --json)",
    "Bash(epigram pii scan:*)",  # reads only the files named and prints kinds and offsets, never values
    "Bash(epigram jobs list)",  # read-only; one job goes through the epigram_jobs MCP tool
    "Bash(epigram jobs list --json)",
    "Bash(epigram byok list)",
    "Bash(epigram byok list --json)",
    "Bash(epigram guard test:*)",  # runs the project's guards on text; --root and secrets files are denied
    "Bash(epigram generate prompt * --dry-run)",
    "Bash(epigram generate eval * --dry-run)",
    "Bash(epigram prompts:*)",
    "Bash(epigram canary status)",
    "Bash(epigram canary status --json)",
    "Bash(epigram feedback stats:*)",
    "Bash(epigram eval * --model mock)",  # ends with the mock model, so it is free; every other run asks
    "Bash(epigram eval * --model mock --json)",
    *(f"mcp__epigram__{t}" for t in MCP_READ_TOOLS),
}
# Commands that delete data, change stored keys or change a server always ask the user, even under a broader allow rule.
ASK = {"Bash(epigram purge:*)", "Bash(epigram jobs cancel:*)", "Bash(epigram byok set:*)", "Bash(epigram byok delete:*)", "Bash(epigram byok rewrap:*)",
       "Bash(epigram export feedback:*)", "Bash(epigram deploy:*)"}
DENY = {"Read(./.env)", "Read(./.env.*)", "Read(./epigram-data/**)",
        "Bash(epigram guard test*--root*)", "Bash(epigram guard test*.env*)", "Bash(epigram guard test*epigram-data*)",
        "Bash(epigram eval*--root*)"}
MCP = {"mcpServers": {"epigram": {"command": "epigram", "args": ["mcp"]}}}

_KEY = re.compile(r"^([a-z][a-z-]*): (.+)$")
_YAML_INDICATORS = set("!&*[]{}|>'\"%@`,?:-#")


def frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse the `key: value` subset of YAML frontmatter used by the kit; stricter than YAML so YAML accepts it."""
    lines = text.split("\n")
    assert lines[0] == "---", "frontmatter must start on line 1"
    end = lines.index("---", 1)
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        m = _KEY.match(line)
        assert m, f"not a `key: value` line: {line!r}"
        key, value = m.group(1), m.group(2).strip()
        assert key not in meta, f"duplicate key {key}"
        assert value[0] not in _YAML_INDICATORS, f"{key}: value starts with a YAML indicator"
        assert ": " not in value and " #" not in value, f"{key}: value is not a plain YAML scalar"
        meta[key] = value
    return meta, "\n".join(lines[end + 1:])


def _kit_paths() -> dict[str, Path]:
    """Project-relative path -> kit source file, with the manager's `dot_` mapping."""
    out = {}
    for src in KIT.rglob("*"):
        if src.is_file() and "__pycache__" not in src.parts and src.suffix != ".pyc":
            rel = src.relative_to(KIT).parts
            out["/".join("." + p[4:] if p.startswith("dot_") else p for p in rel)] = src
    return out


def _new(tmp_path: Path) -> Path:
    dest = tmp_path / "proj"
    assert main(["new", str(dest), "--agent", "claude"]) == 0
    return dest


def test_files_valid():
    paths = _kit_paths()
    assert not any(p.startswith(".claude/commands/") for p in paths), "commands are merged into skills"
    assert {p for p in paths if p.startswith(".claude/skills/")} == {f".claude/skills/{s}/SKILL.md" for s in SKILLS}
    assert {p for p in paths if p.startswith(".claude/agents/")} == {f".claude/agents/{a}.md" for a in AGENTS}

    for skill in SKILLS:
        text = paths[f".claude/skills/{skill}/SKILL.md"].read_text(encoding="utf-8")
        meta, body = frontmatter(text)
        assert meta["name"] == skill
        assert set(meta) <= {"name", "description", "allowed-tools"}
        assert 0 < len(meta["description"]) < 1024
        assert LOOKUP in body, f"{skill}: missing the shared lookup section"
        assert body.endswith(VERIFY), f"{skill}: must end with the shared verify step"
        assert len(text.splitlines()) < 80
        assert "epigram:managed" not in text and "{{" not in text

    tools_by_agent = {}
    for agent in AGENTS:
        meta, body = frontmatter(paths[f".claude/agents/{agent}.md"].read_text(encoding="utf-8"))
        assert meta["name"] == agent
        assert 0 < len(meta["description"]) < 1024
        assert body.strip()
        tools = [t.strip() for t in meta["tools"].split(",")]
        for tool in tools:
            assert tool in BUILTIN_TOOLS or tool in {f"mcp__epigram__{t}" for t in MCP_TOOLS}, tool
        tools_by_agent[agent] = set(tools)
        assert "epigram check --full" in body
    assert BUILTIN_TOOLS <= tools_by_agent["epigram-implementer"]
    reviewer = tools_by_agent["epigram-reviewer"]
    assert not reviewer & {"Edit", "Write", "MultiEdit", "NotebookEdit", "mcp__epigram__epigram_generate"}

    settings = json.loads(paths[".claude/settings.json"].read_text(encoding="utf-8"))
    assert set(settings) == {"permissions", "hooks"}
    assert settings["hooks"] == HOOKS
    assert set(settings["permissions"]) == {"allow", "ask", "deny"}
    assert set(settings["permissions"]["allow"]) == ALLOW
    assert set(settings["permissions"]["ask"]) == ASK
    assert set(settings["permissions"]["deny"]) == DENY
    assert json.loads(paths[".mcp.json"].read_text(encoding="utf-8")) == MCP

    claude = paths["CLAUDE.md"].read_text(encoding="utf-8")
    assert claude.startswith("@AGENTS.md\n")
    assert len(claude.splitlines()) < 60
    for skill in SKILLS:
        assert f"`{skill}`" in claude
    for agent in AGENTS:
        assert f"`{agent}`" in claude


def test_init_lists_all_kit_files_in_lock(tmp_path, capsys):
    dest = _new(tmp_path)
    lock = json.loads((dest / ".epigram" / "agent.lock").read_text(encoding="utf-8"))
    assert lock["agents"] == ["claude"]
    expected = set()
    for rel, src in _kit_paths().items():
        text = src.read_text(encoding="utf-8")
        assert (dest / rel).is_file(), rel
        if "epigram:managed:start" in text:
            expected.add(f"{rel}#claude")
        else:
            expected.add(rel)
            assert (dest / rel).read_text(encoding="utf-8") == text, rel
    kit_keys = {k for k in lock["files"] if not k.startswith("AGENTS.md#")}
    assert kit_keys == expected
    capsys.readouterr()
    assert main(["--json", "agent", "status", "--root", str(dest)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert {f["path"]: f["state"] for f in status["data"]["files"]} == {k: "ok" for k in lock["files"]}


def test_hook_command_runs(tmp_path):
    dest = _new(tmp_path)
    event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(dest / "app" / "routes" / "chat.py")},
    }
    hook = HOOKS["PostToolUse"][0]["hooks"][0]["command"]
    assert hook.startswith("epigram ")
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(dest), "PATH": f"{Path(EPIGRAM).parent}{os.pathsep}{os.environ['PATH']}"}
    res = subprocess.run(hook, shell=True, input=json.dumps(event), cwd=dest / "app", env=env,
                         capture_output=True, text=True, timeout=120, check=False)
    assert res.returncode == 0, res.stdout + res.stderr


def _rule_matches(rule: str, command: str) -> bool:
    """Claude Code's documented Bash rule matching (https://code.claude.com/docs/en/permissions#wildcard-patterns):
    no `*` is an exact match; `*` matches any text including spaces; a trailing ` *` (or `:*`) also matches the bare
    command when it is the only wildcard."""
    import fnmatch

    pattern = rule[len("Bash("):-1]
    if pattern.endswith(":*"):
        pattern = pattern[:-2] + " *"
    if "*" not in pattern:
        return command == pattern
    if pattern.endswith(" *") and pattern.count("*") == 1 and command == pattern[:-2]:
        return True
    return fnmatch.fnmatchcase(command, pattern)  # the kit's rules contain no `?` or `[`


def test_kit_allow_rules_exclude_root_option():
    settings = json.loads((KIT / "dot_claude/settings.json").read_text(encoding="utf-8"))
    bash = [r for r in settings["permissions"]["allow"] if r.startswith("Bash(")]
    allowed = ("epigram check", "epigram check --full", "epigram test", "epigram test -q", "epigram api Chat", "epigram routes")
    for command in allowed:
        assert any(_rule_matches(r, command) for r in bash), command
    risky = (
        "epigram check --root /tmp/other --full", "epigram check --full --root /tmp/other", "epigram check --root=/x",
        "epigram check app/x.py --root /tmp/other", "epigram test --root /tmp/other", "epigram test tests/ --root /x",
        "epigram test -p evil_plugin", "epigram test --basetemp=/tmp/x", "epigram test -q -p x", "epigram test ../other",
        "epigram agent brief --root /tmp/other", "epigram agent update", "epigram agent init --agent codex",
        "epigram routes --root /tmp/other", "epigram --root /tmp/other check --full",
        "epigram traces --root /tmp/other", "epigram byok list --root /tmp/other", "epigram purge --tenant acme --yes",
        "epigram byok set --tenant acme --provider openai", "epigram byok rewrap",
        "epigram jobs list --root /tmp/other", "epigram jobs cancel 0123", "epigram jobs show 0123",
    )
    for command in risky:
        assert not any(_rule_matches(r, command) for r in bash), command


def test_kit_guard_test_rules():
    perms = json.loads((KIT / "dot_claude/settings.json").read_text(encoding="utf-8"))["permissions"]
    allowed = lambda c: any(_rule_matches(r, c) for r in perms["allow"] if r.startswith("Bash("))
    denied = lambda c: any(_rule_matches(r, c) for r in perms["deny"] if r.startswith("Bash("))
    for command in ("epigram guard test --route /chat in.txt", "epigram guard test --side output -"):
        assert allowed(command) and not denied(command), command
    for command in ("epigram guard test .env", "epigram guard test < .env.local", "epigram guard test epigram-data/x",
                    "epigram guard test --root /tmp/other -", "epigram guard test - --root=/x"):
        assert denied(command), command
