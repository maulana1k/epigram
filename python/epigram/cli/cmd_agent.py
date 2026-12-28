"""`epigram agent init|update|status|brief`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from epigram import agentkit
from epigram.agentkit.manager import AGENT_CHOICES, canonical_agent
from epigram.cli._common import EXIT_USAGE, CliError, emit, profile_of, root_of, stdout_to_stderr


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("agent", parents=[common], help="manage the AI coding agent kit")
    asub = p.add_subparsers(dest="action", metavar="ACTION", required=True)
    init = asub.add_parser("init", parents=[common], help="add an agent kit to this project")
    init.add_argument("--agent", choices=AGENT_CHOICES,
                      help="agent kit to add; cursor is an alias of grok (default: the agent epigram detects)")
    asub.add_parser("update", parents=[common], help="refresh managed agent files from this epigram version")
    asub.add_parser("status", parents=[common], help="list agent files and report edits or an outdated kit")
    brief = asub.add_parser("brief", parents=[common], help="print the project state for an agent's first message")
    brief.add_argument("--hook", action="store_true",
                       help="run as a session start hook (reads hook JSON on stdin; always exits 0)")
    p.set_defaults(func=run)


def _detect(root: Path) -> tuple[str, str]:
    """(agent, how it was found) for `init` without `--agent`: the agent running this command, else the only one set
    up in the project, else the only one installed. Two candidates are a question for the user, not a guess."""
    running = agentkit.running_agent()
    if running:
        return running, "running"
    for source, found in (("project", agentkit.project_agents(root)), ("installed", agentkit.installed_agents())):
        if len(found) == 1:
            return found[0], source
        if found:
            raise CliError(f"found more than one coding agent ({', '.join(found)}); choose one with --agent", EXIT_USAGE)
    raise CliError("no coding agent found; choose one with --agent claude, grok or codex", EXIT_USAGE)


def _hook_note(message: str) -> int:
    print(f"epigram agent brief --hook: {message}", file=sys.stderr)
    return 0


def _brief_hook(args: argparse.Namespace) -> int:
    """Session start hook. Claude Code and Codex add plain stdout to the session; Grok Build reads a JSON object.
    Nothing here may stop a session from starting, so every failure is a note on stderr with exit 0."""
    from epigram.agentkit.brief import collect, render
    from epigram.cli.cmd_check import grok_runs_own_hook, hook_root, read_hook_input

    payload = read_hook_input()
    explicit = args.root if args.root not in (".", "") else None
    root = hook_root(explicit, payload)
    if root is None:
        return _hook_note("no epigram.toml found; no brief")
    if grok_runs_own_hook("sessionStart", "epigram agent brief", explicit, root, payload):
        return 0
    try:
        with stdout_to_stderr():
            text = render(collect(root, profile_of(args)))
        text = json.dumps({"additional_context": text}) if "cursor_version" in payload else text
        encoding = sys.stdout.encoding or "utf-8"
        print(text.encode(encoding, "backslashreplace").decode(encoding))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - app code runs here and may raise anything
        return _hook_note(f"{type(exc).__name__}; no brief, run `epigram check` to see why")
    return 0


def _guard(fn):
    try:
        return fn()
    except agentkit.AgentKitError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    except OSError as exc:
        raise CliError(f"agent kit: {exc}") from exc


def _need_project(args: argparse.Namespace):
    root = root_of(args)
    if not (root / "epigram.toml").exists():
        raise CliError(f"no epigram.toml in {root}; run inside an epigram project or pass --root", EXIT_USAGE)
    return root


def run(args: argparse.Namespace) -> int:
    if args.action == "brief" and args.hook:
        return _brief_hook(args)
    root = _need_project(args)
    if args.action == "brief":
        from epigram.agentkit.brief import collect, render

        with stdout_to_stderr():
            brief = collect(root, profile_of(args))
        return emit(args, command="agent brief", ok=True, data=brief, human=lambda: print(render(brief)))
    if args.action == "status":
        data, diags = _guard(lambda: agentkit.status(root))

        def human_status() -> None:
            print(f"agents: {', '.join(data['agents']) or 'none'} (kit written by epigram {data['epigram']})")
            for f in data["files"]:
                print(f"  {f['state']:<8} {f['path']}")

        return emit(args, command="agent status", ok=True, data=data, diagnostics=diags, human=human_status)

    extra_data = {}
    if args.action == "init":
        agent, source = (canonical_agent(args.agent), "flag") if args.agent else _detect(root)
        extra_data = {"agent": agent, "agent_source": source}
        result = _guard(lambda: agentkit.sync(root, add_agents=[agent]))
    else:
        if agentkit.read_lock(root) is None:
            raise CliError(f"no {agentkit.LOCK_PATH}; run `epigram agent init` first", EXIT_USAGE)
        result = _guard(lambda: agentkit.sync(root))

    def human() -> None:
        if extra_data.get("agent_source") not in (None, "flag"):
            print(f"detected: {extra_data['agent']} ({extra_data['agent_source']})")
        print(f"agents: {', '.join(result.agents) or 'none'}")
        for f in result.files:
            extra = f" (wrote {f.epigram_new})" if f.epigram_new else ""
            print(f"  {f.action:<9} {f.path}{extra}")

    return emit(
        args,
        command=f"agent {args.action}",
        ok=True,
        data={**result.to_json(), **extra_data},
        diagnostics=result.diagnostics,
        human=human,
    )
