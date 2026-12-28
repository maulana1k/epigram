"""`epigram new <dir> [--template chat|minimal|local] [--agent claude|grok|codex|none] [--force]`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from epigram import agentkit
from epigram._version import __version__
from epigram.cli._common import EXIT_USAGE, CliError, emit, wants_json
from epigram.cli.cmd_schema import PROJECT_SCHEMA_PATH, schema_text

TEMPLATES = ("chat", "minimal", "local")
PLACEHOLDER = "{{project_name}}"
VERSION_PLACEHOLDER = "{{epigram_version}}"
SKIP = {"__pycache__"}
AGENT_CHOICES = ("claude", "grok", "cursor", "codex")  # cursor: alias of grok


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("new", parents=[common], help="scaffold a new project")
    p.add_argument("dir", help="directory to create (must be empty or absent)")
    p.add_argument("--template", choices=TEMPLATES, default="chat", help="starter template (default: chat)")
    p.add_argument(
        "--agent",
        choices=(*AGENT_CHOICES, "none"),
        default=None,
        help="agent kit to set up (default: ask when interactive, otherwise the agent running this command, or none)",
    )
    p.add_argument("--force", action="store_true",
                   help="create the project even inside another epigram project (an epigram.toml in a parent directory)")
    p.set_defaults(func=run)


def enclosing_project(dest: Path) -> Path | None:
    """The nearest directory at or above `dest` that holds an epigram.toml, or None."""
    for folder in (dest.resolve(), *dest.resolve().parents):
        if (folder / "epigram.toml").is_file():
            return folder
    return None


def _copy_tree(src, dest: Path, name: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir(), key=lambda e: e.name):
        if entry.name in SKIP or entry.name.endswith(".pyc"):
            continue
        # Dotfiles are stored as `dot_<name>` so packaging tools never drop them.
        target = dest / ("." + entry.name[4:] if entry.name.startswith("dot_") else entry.name)
        if entry.is_dir():
            _copy_tree(entry, target, name)
            continue
        data = entry.read_bytes()
        try:
            text = data.decode("utf-8").replace(PLACEHOLDER, name).replace(VERSION_PLACEHOLDER, __version__)
            data = text.encode("utf-8")
        except UnicodeDecodeError:
            pass
        target.write_bytes(data)


def _is_tty() -> bool:
    return sys.stdin.isatty()


def _choose_agent(args: argparse.Namespace) -> tuple[str, str]:
    """(agent, source). `--agent` wins. In a terminal epigram asks; the default is the agent running this command, else
    the first one installed, else `claude`. Without a terminal it is the running agent, or `none`."""
    if args.agent is not None:
        return agentkit.canonical_agent(args.agent), "flag"
    running = agentkit.running_agent()
    if wants_json(args) or not _is_tty():
        if running:
            print(f"agent kit: {running} (detected; --agent none leaves it out)", file=sys.stderr)
            return running, "running"
        print("agent kit: none (no coding agent detected; add one later with `epigram agent init`)", file=sys.stderr)
        return "none", "default"
    default = running or next(iter(agentkit.installed_agents()), "claude")
    print(f"Set up an AI coding agent kit? [claude/grok/codex/none] ({default}): ", end="", file=sys.stderr, flush=True)
    answer = (input() or default).strip().lower()
    if answer not in (*AGENT_CHOICES, "none"):
        raise CliError(f"unknown agent {answer!r}; choose claude, grok, codex or none", EXIT_USAGE)
    return agentkit.canonical_agent(answer), "asked"


def run(args: argparse.Namespace) -> int:
    dest = Path(args.dir)
    agent, agent_source = _choose_agent(args)
    if agent != "none" and agent not in agentkit.available_agents():
        raise CliError(f"the {agent} kit is not available yet in this build", EXIT_USAGE)
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise CliError(f"{dest} exists and is not empty; choose a new directory")
    outer = None if args.force else enclosing_project(dest)
    if outer is not None:
        from epigram.diagnostics import Diagnostic

        hint = "run epigram new outside the project, for example `cd ..` first, or pass --force to nest it anyway"
        message = f"{dest} is inside the epigram project at {outer}; a nested project would be confusing ({hint})"
        diagnostic = Diagnostic.of("F117", f"{dest} is inside the epigram project at {outer}",
                                   file=str(outer / "epigram.toml"), hint=hint)
        raise CliError(message, EXIT_USAGE, diagnostic)
    from importlib import resources

    src = resources.files("epigram").joinpath("templates", "project", args.template)
    if not src.is_dir():
        raise CliError(f"template {args.template!r} is missing from this install")
    name = dest.resolve().name
    try:
        _copy_tree(src, dest, name)
        # Editors read this through the `#:schema` line at the top of the template's epigram.toml.
        (dest / PROJECT_SCHEMA_PATH).parent.mkdir(parents=True, exist_ok=True)
        (dest / PROJECT_SCHEMA_PATH).write_text(schema_text(), encoding="utf-8")
        agentkit.sync(dest, add_agents=[] if agent == "none" else [agent], template=args.template, project=name)
    except agentkit.AgentKitError as exc:
        raise CliError(str(exc)) from exc
    except OSError as exc:
        raise CliError(f"cannot create {dest}: {exc}") from exc

    def human() -> None:
        print(f"Created {args.template} project in {dest}")
        print("\nNext steps:")
        print(f"  cd {dest}")
        if args.template == "local":
            print("  # put a GGUF model file at models/model.gguf (epigram never downloads models)")
            print("  epigram doctor")
        print("  epigram dev")
        print("  epigram test")

    data = {"dir": str(dest), "template": args.template, "agent": agent, "agent_source": agent_source}
    return emit(args, command="new", ok=True, data=data, human=human)
