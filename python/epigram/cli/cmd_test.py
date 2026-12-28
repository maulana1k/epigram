"""`epigram test [pytest args]`: pytest in the project with the epigram.testing fixtures."""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

from epigram.cli._common import EXIT_USAGE, CliError, emit, real_path, root_of, wants_json

NO_PYTEST = "pytest is not installed in this Python, so the tests cannot run"
NO_PYTEST_HINT = "install it with `pip install pytest`"

# pytest options that load code, delete or write outside the project, or move pytest's root (an agent
# allowed to run `epigram test` must not get arbitrary code loading through it). Refused before and after `--`.
_REFUSED_LONG = {
    "--basetemp": "it deletes and recreates the directory it names",
    "--rootdir": "it moves pytest's root out of the project",
    "--confcutdir": "it changes which conftest.py files load",
    "--override-ini": "it overrides the project's pytest configuration",
    "--config-file": "it loads another pytest configuration",
    "--pyargs": "it imports test modules by package name from anywhere on sys.path",
}
_REFUSED_SHORT = {
    "p": "it loads a plugin module",
    "c": "it loads another pytest configuration",
    "o": "it overrides the project's pytest configuration",
}
_SHORT_WITH_VALUE = set("kmrWn")  # short options whose value follows in the same argument (-kEXPR): stop scanning


def _refused(arg: str) -> str | None:
    """The reason `arg` is refused, or None."""
    if arg.startswith("--"):
        name = arg.split("=", 1)[0]
        return f"{name}: {_REFUSED_LONG[name]}" if name in _REFUSED_LONG else None
    if arg.startswith("-") and len(arg) > 1:
        for ch in arg[1:]:  # a group like -xp names several short options
            if ch in _REFUSED_SHORT:
                return f"-{ch}: {_REFUSED_SHORT[ch]}"
            if ch in _SHORT_WITH_VALUE:
                return None
    return None


def check_pytest_args(root: Path, extra: list[str]) -> None:
    """Raise CliError (exit 2) for a refused option or a test path outside the project."""
    for arg in extra:
        reason = _refused(arg)
        if reason is not None:
            raise CliError(f"epigram test refuses the pytest option {reason}; run pytest directly if you need it",
                           EXIT_USAGE)
        if arg.startswith("-") or not arg:
            continue
        target = arg.split("::", 1)[0]
        if not (target.startswith(("/", "~", ".")) or "/" in target or "\\" in target):
            continue  # not path-like: a -k expression, a -m marker or another option's value
        path = Path(target).expanduser()
        resolved = real_path(path if path.is_absolute() else root / path)
        if not resolved.is_relative_to(root):
            raise CliError(f"epigram test refuses {arg!r}: outside the project {root}", EXIT_USAGE)


def has_pytest() -> bool:
    return importlib.util.find_spec("pytest") is not None


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser(
        "test", parents=[common], help="run the project's tests (pytest)",
        description="Run pytest in the project. Every argument other than --root, --profile, --json and --help "
        "is passed to pytest unchanged; after `--`, everything is. Options that load code or reach outside the "
        "project (-p, -c, -o, --basetemp, --rootdir, --confcutdir, --override-ini, --config-file, --pyargs) and "
        "test paths outside the project are refused.",
    )
    # `main.split_test_args` fills this before argparse sees the pytest arguments (so `-v`, `-k EXPR` work).
    p.add_argument("pytest_args", nargs="*", help="passed to pytest")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    root = root_of(args)
    extra = list(args.pytest_args)
    check_pytest_args(root, extra)
    if not has_pytest():
        raise CliError(f"{NO_PYTEST}; {NO_PYTEST_HINT}")
    cmd = [sys.executable, "-m", "pytest", "-p", "epigram.testing", *extra]
    if not wants_json(args):
        return subprocess.run(cmd, cwd=root, check=False).returncode  # pytest's own exit code is passed through
    # --json: stdout carries only the envelope, so pytest's output goes to stderr.
    code = subprocess.run(cmd, cwd=root, check=False, stdout=sys.stderr, stderr=sys.stderr).returncode
    emit(args, command="test", ok=code == 0, data={"exit_code": code, "pytest_args": extra})
    return code
