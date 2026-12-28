"""Claude Code headless adapter (`claude -p`). Running it costs real usage: run on demand only.

Flags, checked against `claude --help` (Claude Code 2.1.353) and the docs pages code.claude.com/docs/en/headless,
/cli-reference and /mcp on 2026-12-22. No prompt was run while writing this adapter.

| Flag | Why |
|---|---|
| `-p <prompt>` | non-interactive run; cwd is the fresh project, so its CLAUDE.md, skills, agents and hooks apply |
| `--output-format json` | one JSON result with `num_turns`, `total_cost_usd`, `duration_ms`, `is_error`, `subtype` |
| `--max-turns N` | from task.toml. Documented in /cli-reference (print mode only) but not listed by `--help` |
| `--setting-sources project` | load only the project's `.claude/settings.json`: no user settings, hooks, plugins |
| `--permission-mode acceptEdits` | file edits without prompts; other Bash still needs an allow rule |
| `--permission-prompts none` | nothing waits for an answer; calls that would prompt are denied |
| `--strict-mcp-config` | ignore MCP servers from `~/.claude.json`, plugins and `.mcp.json` ... |
| `--mcp-config <project>/.mcp.json` | ... and load exactly the kit's `epigram` server (kit on only) |
| `--no-session-persistence` | trials do not clutter the user's session list |

MCP approval: per /mcp, `claude -p` cannot show the approval prompt and loads project `.mcp.json` servers without
asking. The least-privilege choice is therefore to restrict rather than approve: `--strict-mcp-config` plus
`--mcp-config` with the project's own `.mcp.json` loads only `epigram` and nothing from the user's machine. The epigram
MCP tools are allowed by the kit's `permissions.allow` list. Whether `--mcp-config` servers would ever need approval
is not stated in the docs (unverified).

Hooks inherit the agent's environment (ASSUMPTION, unverified until the first real run): the trial's `bin/` is first
on PATH so the kit's `epigram check --hook post` resolves to the logging shim. Check `hook.jsonl` after the first trial.

Kit off: the project has no `.claude/`, no `.mcp.json` and no CLAUDE.md (AGENTS.md is part of every template). To
compare like with like, the agent gets the kit's Bash allow rules through `--allowedTools`, so it may still run
`epigram check` and `epigram test`; what differs is the kit's context, skills, hooks and MCP server.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from importlib import resources
from pathlib import Path
from typing import Any

from harness import AgentResult, Task, TrialContext


def kit_bash_allow_rules() -> list[str]:
    """The `Bash(...)` allow rules of the Claude kit shipped with the installed epigram."""
    settings = resources.files("epigram").joinpath("agentkit", "kits", "claude", "dot_claude", "settings.json")
    data = json.loads(settings.read_text(encoding="utf-8"))
    return [r for r in data.get("permissions", {}).get("allow", []) if r.startswith("Bash(")]


def build_command(
    claude: str, task: Task, project: Path, ctx: TrialContext, *, model: str | None, max_budget_usd: float | None
) -> list[str]:
    cmd = [
        claude, "-p", task.prompt,
        "--output-format", "json",
        "--max-turns", str(ctx.max_turns),
        "--setting-sources", "project",
        "--permission-mode", "acceptEdits",
        "--permission-prompts", "none",
        "--no-session-persistence",
        "--strict-mcp-config",
    ]
    if model:
        cmd += ["--model", model]
    if max_budget_usd is not None:
        cmd += ["--max-budget-usd", f"{max_budget_usd:g}"]
    if ctx.kit:
        # `claude -p` skips the trust dialog and ignores an untrusted project's .claude/settings.json (hooks and
        # permissions). A real user accepts the trust prompt once; passing the kit's settings explicitly with
        # --settings reproduces that state without editing the user's global Claude config.
        # Claude Code treats <project>/.claude/settings.json as the project's own (untrusted) settings even when it
        # is passed with --settings, so pass an identical copy that lives outside the project.
        settings_copy = (ctx.trial_dir / "claude-settings.json").resolve()  # absolute: claude runs with cwd=project
        settings_copy.write_text((project / ".claude" / "settings.json").read_text(encoding="utf-8"), encoding="utf-8")
        cmd += ["--settings", str(settings_copy)]
        cmd += ["--mcp-config", str(project / ".mcp.json")]
    else:
        # Comma-separated in one argument (documented form); last, because the option takes several values.
        cmd += ["--allowedTools", ",".join(kit_bash_allow_rules())]
    return cmd


def parse_output(stdout: str) -> dict[str, Any]:
    """The `--output-format json` result object (the last JSON line if there are several)."""
    for line in reversed([ln for ln in stdout.splitlines() if ln.strip()]):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


class ClaudeAgent:
    name = "claude"

    def __init__(self, model: str | None = None, max_budget_usd: float | None = None):
        self.model = model
        self.max_budget_usd = max_budget_usd

    def run(self, task: Task, project: Path, ctx: TrialContext) -> AgentResult:
        claude = shutil.which("claude", path=ctx.env.get("PATH"))
        if claude is None:
            return AgentResult(exit_code=None, turns=None, cost_usd=None, wall_s=0.0, error="claude is not on PATH")
        cmd = build_command(claude, task, project, ctx, model=self.model, max_budget_usd=self.max_budget_usd)
        (ctx.trial_dir / "command.json").write_text(json.dumps(cmd, indent=2))
        start = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd, cwd=project, env=ctx.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=ctx.timeout_s, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            (ctx.trial_dir / "agent-stdout.txt").write_text(out)
            return AgentResult(exit_code=None, turns=None, cost_usd=None, wall_s=time.perf_counter() - start,
                               timed_out=True, error=f"timed out after {ctx.timeout_s:.0f} s")
        wall = time.perf_counter() - start
        (ctx.trial_dir / "agent-stdout.txt").write_text(proc.stdout)
        (ctx.trial_dir / "agent-stderr.txt").write_text(proc.stderr)
        data = parse_output(proc.stdout)
        error = None
        if proc.returncode != 0 or data.get("is_error"):
            error = f"claude exit {proc.returncode}, subtype {data.get('subtype')!r}: {proc.stderr.strip()[-500:]}"
        return AgentResult(
            exit_code=proc.returncode,
            turns=data.get("num_turns"),
            cost_usd=data.get("total_cost_usd"),
            wall_s=wall,
            error=error,
            raw={k: data.get(k) for k in ("subtype", "is_error", "num_turns", "total_cost_usd", "duration_ms",
                                          "session_id", "usage")},
        )
