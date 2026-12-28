"""`epigram check [PATHS...] [--full] [--owned] [--hook pre|post|stop]`.

Exit codes: 0 no errors, 1 errors found, 2 usage. With `--hook` (Claude Code, Codex or Grok Build hooks; the payload shape is auto-detected) the result goes to stderr and
the exit code is 2 when the agent should act on it, else 0. Grok Build hooks always exit 0: its
`afterFileEdit` prints to stderr only and its `stop` returns a `followup_message` on stdout (the docs state exit
code 2 only as "block the action", not per event).

A hook never exits 2 for anything but a real check result: the payload is read first, the project root comes from
`--root`, the payload's `cwd`, `$CLAUDE_PROJECT_DIR`, then the nearest `epigram.toml` above the working directory, and
no project, a usage error or a config error is a note on stderr with exit 0. A Claude Code or Codex stop payload with
`stop_hook_active: true` always exits 0, so the Stop hook cannot loop.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from epigram.cli._common import (
    EXIT_OK,
    EXIT_USAGE,
    CliError,
    emit,
    format_table,
    profile_of,
    root_of,
    stdout_to_stderr,
)
from epigram.errors import EpigramError

HOOK_BLOCK = 2  # Claude Code and Codex: exit 2 shows stderr to the agent
_HOOK_SUFFIXES = (".py", ".toml")


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser(
        "check", parents=[common], help="verify the project: config, routes, API usage, rules (--full: types, tests)",
        description="Run the checks that need no server and no model. PATHS limit the source checks to those files "
        "or directories; config and route discovery always run on the whole project.",
    )
    p.add_argument("paths", nargs="*", metavar="PATHS", help="files or directories to check (default: the project)")
    p.add_argument("--full", action="store_true", help="also run the type checker (if installed) and the tests")
    p.add_argument("--owned", action="store_true", help="print the risk ledger of owned customizations")
    p.add_argument("--hook", choices=("pre", "post", "stop"), help="run as a Claude Code, Codex or Grok Build hook (reads hook JSON on stdin; never exits 2 for usage errors)")
    p.set_defaults(func=run)


def _resolve_paths(root: Path, raw: list[str]) -> list[Path]:
    out: list[Path] = []
    for item in raw:
        given = Path(item)
        candidates = [given] if given.is_absolute() else [Path.cwd() / given, root / given]
        found = next((c.resolve() for c in candidates if c.exists()), None)
        if found is None:
            raise CliError(f"{item}: no such file or directory", EXIT_USAGE)
        if not found.is_relative_to(root):
            raise CliError(f"{item}: outside the project {root}", EXIT_USAGE)
        if found.is_dir():
            out += sorted(p for p in found.rglob("*.py") if "__pycache__" not in p.parts)
        else:
            out.append(found)
    return out


def read_hook_input() -> dict[str, Any]:
    try:
        text = sys.stdin.read() if sys.stdin is not None and not sys.stdin.isatty() else ""
    except (OSError, ValueError):
        return {}
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


_PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.MULTILINE)


def _edited_files(payload: dict[str, Any]) -> list[str]:
    """The files an edit hook names: `tool_input.file_path` (Claude Code), the file headers of an `apply_patch` text
    (Codex, one patch can change several files), or a top-level `file_path` (Grok Build afterFileEdit)."""
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        if isinstance(tool_input.get("file_path"), str):
            return [tool_input["file_path"]]
        texts = [v for v in tool_input.values() if isinstance(v, str)]
    else:
        texts = [tool_input] if isinstance(tool_input, str) else []
    patched = [f for text in texts if "*** Begin Patch" in text for f in _PATCH_FILE.findall(text)]
    if patched:
        return patched
    top = payload.get("file_path")
    return [top] if isinstance(top, str) and top else []


def _hook_file(root: Path, payload: dict[str, Any]) -> tuple[bool, list[Path] | None]:
    """(should run, scope) for a PostToolUse payload. Files outside the project or not .py/.toml are ignored;
    an epigram.toml change or a deleted file can affect every file, so it checks the whole project."""
    files = [f for f in _edited_files(payload) if f]
    if not files:
        return True, None
    base = Path(payload["cwd"]) if isinstance(payload.get("cwd"), str) else root
    scope: list[Path] = []
    whole = False
    for name in files:
        try:
            path = (base / name).resolve()  # an absolute name replaces the base
        except (OSError, ValueError):
            continue
        if not path.is_relative_to(root) or path.suffix not in _HOOK_SUFFIXES:
            continue
        if path.suffix == ".toml" or not path.exists():
            whole = True
        scope.append(path)
    if not scope:
        return False, None
    return True, None if whole else scope


def _render(diags: list[Any]) -> str:
    return "\n".join(d.render() for d in diags)


def _grok_stop(root: Path, payload: dict[str, Any], profile: Any) -> int:
    """Grok Build `stop` hook (stdin has `status` and `loop_count`). Errors become one `followup_message` on stdout
    (Grok submits it as the next user message); never a second one. Exit is always 0."""
    from epigram.check.engine import run_check

    if payload.get("status") != "completed" or payload.get("loop_count", 0) != 0:
        return EXIT_OK
    with stdout_to_stderr():  # Grok Build reads stdout as JSON
        result = run_check(root, full=True, profile=profile)
    if result.ok:
        return EXIT_OK
    message = f"{_render(result.diagnostics)}\nepigram check --full: {result.counts['error']} error(s); fix them before finishing"
    print(json.dumps({"followup_message": message.strip()}))
    return EXIT_OK


def _project_above(start: Path) -> Path | None:
    """The nearest directory at or above `start` that holds an epigram.toml."""
    try:
        start = start.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):  # ValueError: a null byte or a lone surrogate
        return None
    return next((d for d in (start, *start.parents) if (d / "epigram.toml").is_file()), None)


def hook_root(explicit: str | None, payload: dict[str, Any]) -> Path | None:
    """The project a hook runs on: explicit `--root`, the payload's `cwd`, `$CLAUDE_PROJECT_DIR`, then the working
    directory; each is walked up to the nearest epigram.toml (an agent that cd'd into app/ still finds its project)."""
    cwd = payload.get("cwd")
    for candidate in (explicit, cwd if isinstance(cwd, str) else None, os.environ.get("CLAUDE_PROJECT_DIR"), "."):
        if candidate and candidate.strip():
            found = _project_above(Path(candidate))
            if found is not None:
                return found
    return None


def grok_runs_own_hook(event: str, command: str, explicit: str | None, root: Path, payload: dict[str, Any]) -> bool:
    """True when Grok Build runs a hook of the Claude kit and the project's Grok hooks hold the same one. Grok Build
    loads `.claude/settings.json` next to `.cursor/hooks.json`, so the agent would get the brief, or the follow-up of
    the stop check, twice. The Claude hooks are the ones with `--root`. In doubt the hook runs."""
    if not explicit or "cursor_version" not in payload:
        return False
    try:
        entries = json.loads((root / ".cursor" / "hooks.json").read_text(encoding="utf-8"))["hooks"][event]
        return any(command in entry["command"] for entry in entries)
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        return False


_NO_PROJECT = ("no epigram.toml found (tried --root, the hook cwd, $CLAUDE_PROJECT_DIR and the parents of the working "
               "directory); nothing checked")


def _hook_note(message: str) -> int:
    print(f"epigram check --hook: {message}", file=sys.stderr)
    return EXIT_OK


def run_hook(args: argparse.Namespace) -> int:
    """Every `--hook` run: read the payload first, then decide. Only a real check result can exit 2."""
    payload = read_hook_input()
    explicit = args.root if args.root not in (".", "") else None
    root = hook_root(explicit, payload)
    if (args.hook == "stop" and root is not None
            and grok_runs_own_hook("stop", "epigram check --hook stop", explicit, root, payload)):
        return EXIT_OK
    if args.hook == "stop" and payload.get("stop_hook_active") is True and "loop_count" not in payload:
        # Claude is already continuing because of this hook: never block again (no loop).
        return _stop_already_active(args, root)
    if root is None:
        return _hook_note(_NO_PROJECT)
    try:
        return _run_hook(args, root, payload)
    except (CliError, EpigramError) as exc:
        return _hook_note(f"{exc}; nothing checked")
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a fault in a hook must not look like a check result
        return _hook_note(f"{type(exc).__name__}: {exc}; nothing checked")


def _stop_already_active(args: argparse.Namespace, root: Path | None) -> int:
    """Report what is still open, if the project can be found, and exit 0 whatever happens."""
    from epigram.check.engine import run_check

    if root is None:
        return _hook_note(_NO_PROJECT)
    try:
        result = run_check(root, full=True, profile=profile_of(args))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a hook that lets Claude stop must not fail
        return _hook_note(f"{exc}")
    if not result.ok:
        print(f"epigram check --full: {result.counts['error']} error(s) still open; run `epigram check --full` to see them",
              file=sys.stderr)
    return EXIT_OK


def _run_hook(args: argparse.Namespace, root: Path, payload: dict[str, Any]) -> int:
    from epigram.check.engine import run_check

    profile = profile_of(args)
    if args.hook == "stop" and "loop_count" in payload:
        return _grok_stop(root, payload, profile)
    if args.hook == "stop":
        result = run_check(root, full=True, profile=profile)
        if result.ok:
            return EXIT_OK
        counts = result.counts
        print(_render(result.diagnostics), file=sys.stderr)
        print(f"epigram check --full: {counts['error']} error(s); fix them before finishing", file=sys.stderr)
        return HOOK_BLOCK
    # post (and pre, reserved: behaves like post without a file)
    run, scope = _hook_file(root, payload) if args.hook == "post" else (True, None)
    if not run:
        return EXIT_OK
    result = run_check(root, paths=scope, profile=profile)
    if result.diagnostics:
        print(_render(result.diagnostics), file=sys.stderr)
    if "tool_input" not in payload and "file_path" in payload:
        return EXIT_OK  # Grok Build afterFileEdit: nothing to block, the stop hook carries the follow-up
    return EXIT_OK if result.ok else HOOK_BLOCK


def run(args: argparse.Namespace) -> int:
    if args.hook:
        return run_hook(args)
    root = root_of(args)
    if not (root / "epigram.toml").exists():
        raise CliError(f"no epigram.toml in {root}; run inside an epigram project or pass --root", EXIT_USAGE)
    if args.owned:
        from epigram.check.engine import run_check

        result = run_check(root, profile=profile_of(args))
        entries = result.index.extra.get("ledger", [])

        def human_owned() -> None:
            if not entries:
                print("no owned customizations: epigram manages everything in this project")
                return
            print(format_table(
                ("KIND", "WHERE", "SINCE", "BYPASSES"),
                [(e["kind"], e["where"], e["since"], "; ".join(e["bypasses"])) for e in entries],
            ))
            print(f"\n{len(entries)} owned customization(s); also in .epigram/ledger.json")

        return emit(args, command="check", ok=True, data={"ledger": entries}, human=human_owned)
    from epigram.check.engine import run_check

    paths = _resolve_paths(root, args.paths) if args.paths else None
    result = run_check(root, paths=paths, full=args.full, profile=profile_of(args))

    def human() -> None:
        print(format_table(
            ("STAGE", "STATUS", "MS"),
            [(s.name, s.status, f"{s.duration_ms:.0f}") for s in result.stages],
        ))
        c = result.counts
        print(f"\n{c['error']} error(s), {c['warning']} warning(s), {c['info']} info")

    return emit(args, command="check", ok=result.ok, data=result.data(), diagnostics=result.diagnostics, human=human)
