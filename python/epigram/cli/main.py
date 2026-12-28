"""`epigram` entry point: argparse subcommands. Exit codes: 0 success, 1 runtime failure, 2 usage or config."""

from __future__ import annotations

import argparse
import importlib
import logging
import sys
from types import ModuleType

from epigram._version import __version__
from epigram.cli._common import EXIT_FAILURE, EXIT_USAGE, CliError, command_of, emit, wants_json
from epigram.diagnostics import visible
from epigram.errors import ConfigError, EpigramError

# Command names -> the module of `epigram.cli` that adds them, in the order `--help` lists them. A command's module is
# imported when that command runs, so `epigram run` does not load the other ones (tests/unit/test_cli_lazy.py).
_MODULES: dict[str, tuple[str, ...]] = {
    "cmd_new": ("new",), "cmd_dev": ("dev",), "cmd_run": ("run",), "cmd_generate": ("generate",), "cmd_test": ("test",),
    "cmd_build": ("build",), "cmd_keys": ("keys",), "cmd_costs": ("costs",), "cmd_logs": ("logs",),
    "cmd_doctor": ("doctor",), "cmd_schema": ("schema",), "cmd_console": ("console",), "cmd_api": ("api",),
    "cmd_routes": ("routes", "openapi"), "cmd_docs": ("docs",), "cmd_check": ("check",), "cmd_agent": ("agent",),
    "cmd_mcp": ("mcp",), "cmd_byok": ("byok",), "cmd_purge": ("purge",), "cmd_traces": ("traces",), "cmd_pii": ("pii",),
    "cmd_jobs": ("jobs",), "cmd_guard": ("guard",), "cmd_export": ("export",), "cmd_feedback": ("feedback",),
    "cmd_canary": ("canary",), "cmd_eval": ("eval",), "cmd_prompts": ("prompts",), "cmd_deploy": ("deploy",),
}
_MODULE_OF = {name: module for module, names in _MODULES.items() for name in names}


def command_modules() -> tuple[ModuleType, ...]:
    """Every command module, imported."""
    return tuple(importlib.import_module(f"epigram.cli.{module}") for module in _MODULES)


class _Parser(argparse.ArgumentParser):
    """Keeps the last usage error message, so `--json` can put it in the error envelope."""

    last_error: str | None = None

    def error(self, message: str):  # type: ignore[override]
        _Parser.last_error = message
        super().error(visible(message))


def build_parser(command: str | None = None) -> argparse.ArgumentParser:
    """The parser of every command, or of `command` alone. The two behave the same for a command line that runs
    `command`: the messages of the top parser never list the commands unless the command is unknown."""
    # Global options are accepted before and after the subcommand; the sub-level default is SUPPRESS so
    # `epigram --root X keys list` is not overwritten by the subparser's own default.
    common = _Parser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS, help="project root (default: .)")
    common.add_argument("--profile", default=argparse.SUPPRESS, help="config profile (default: per command)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=JSON_HELP)
    parser = _Parser(prog="epigram", description="epigram: batteries-included AI backend framework")
    parser.add_argument("--version", action="version", version=f"epigram {__version__}")
    parser.add_argument("--root", default=".", help="project root (default: .)")
    parser.add_argument("--profile", default=None, help="config profile (default: per command)")
    parser.add_argument("--json", action="store_true", default=False, help=JSON_HELP)
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")
    modules = command_modules() if command is None else (importlib.import_module(f"epigram.cli.{_MODULE_OF[command]}"),)
    for mod in modules:
        mod.add_parser(sub, common)
    return parser


JSON_HELP = "print one JSON object on stdout (not for dev and run)"
_VALUE_OPTIONS = ("--root", "--profile")


def _is_global(arg: str) -> bool:
    return arg == "--json" or arg.startswith(tuple(f"{o}=" for o in _VALUE_OPTIONS))


def _command_index(argv: list[str]) -> int:
    """Index of the first argument after epigram's own options, where the command stands. `len(argv)` or more: none."""
    i = 0
    while i < len(argv) and (argv[i] in _VALUE_OPTIONS or _is_global(argv[i])):
        i += 2 if argv[i] in _VALUE_OPTIONS else 1
    return i


def _known_command(argv: list[str]) -> str | None:
    """The command `argv` runs, when that is certain without a parser. None (help, an unknown command, a shortened
    option such as `--prof`) means that the parser needs every command."""
    i = _command_index(argv)
    return argv[i] if i < len(argv) and argv[i] in _MODULE_OF else None


def split_test_args(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """For `epigram test`, separate epigram's own options from the arguments passed through to pytest.

    Returns (epigram argv, pytest args); pytest args is None for every other command. After `test`, the global
    options `--root`, `--profile`, `--json` and `-h`/`--help` stay with epigram; everything else, and everything
    after a `--`, goes to pytest unchanged.
    """
    i = _command_index(argv)
    if i >= len(argv) or argv[i] != "test":
        return argv, None
    head, rest = argv[: i + 1], []
    j = i + 1
    while j < len(argv):
        arg = argv[j]
        if arg == "--":
            rest += argv[j + 1 :]
            break
        if arg in _VALUE_OPTIONS and j + 1 < len(argv):
            head += argv[j : j + 2]
            j += 2
            continue
        (head if _is_global(arg) or arg in ("-h", "--help") else rest).append(arg)
        j += 1
    return head, rest


def _fail(args: argparse.Namespace, exc: Exception, code: int) -> int:
    print("error: " + visible(str(exc), keep="\n\t"), file=sys.stderr)
    if wants_json(args):
        diagnostic = getattr(exc, "diagnostic", None)
        emit(args, command=command_of(args), ok=False, data={"error": str(exc)},
             diagnostics=[diagnostic] if diagnostic is not None else [])
    return code


def _is_hook_run(argv: list[str]) -> bool:
    """`epigram check --hook ...` or `epigram agent brief --hook`: an agent hook, which must never exit 2 for a usage
    error."""
    return ("check" in argv or ("agent" in argv and "brief" in argv)) and any(a == "--hook" or a.startswith("--hook=") for a in argv)


def _usage_error_json(head: list[str]) -> int:
    """`--json` with a usage error: argparse printed the usage on stderr; stdout gets the error envelope."""
    command = next((a for a in head if a in _MODULE_OF), "")
    ns = argparse.Namespace(json=True)
    emit(ns, command=command, ok=False, data={"error": _Parser.last_error or "invalid arguments"})
    return EXIT_USAGE


def _drain_stdin() -> None:
    try:
        if not sys.stdin.isatty():
            sys.stdin.read()
    except (OSError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    epigram_argv, pytest_args = split_test_args(list(sys.argv[1:] if argv is None else argv))
    try:
        args = build_parser(_known_command(epigram_argv)).parse_args(epigram_argv)
    except SystemExit as exc:
        if exc.code not in (0, None) and _is_hook_run(epigram_argv):
            _drain_stdin()  # the hook runner wrote a payload; argparse already printed the usage error
            print("epigram --hook: usage error above; nothing was run", file=sys.stderr)
            return 0
        head = epigram_argv[: epigram_argv.index("--")] if "--" in epigram_argv else epigram_argv
        if exc.code not in (0, None) and "--json" in head:
            return _usage_error_json(head)
        raise
    if pytest_args is not None:
        args.pytest_args = pytest_args
    if args.command not in ("dev", "run"):
        logging.getLogger("epigram").setLevel(logging.ERROR)  # config warnings belong to the server, not to one-shot commands
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        return _fail(args, exc, EXIT_USAGE)
    except CliError as exc:
        return _fail(args, exc, exc.code)
    except EpigramError as exc:
        return _fail(args, exc, EXIT_FAILURE)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
