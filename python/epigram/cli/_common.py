"""Shared helpers for the CLI commands."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from epigram.diagnostics import visible

if TYPE_CHECKING:
    from epigram.config import Config
    from epigram.storage.sqlite import SqliteStore

T = TypeVar("T")

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2  # usage errors and ConfigError


class CliError(Exception):
    """A failure the user can act on: printed as `error: <message>` on stderr, no traceback."""

    def __init__(self, message: str, code: int = EXIT_FAILURE, diagnostic: Any = None):
        super().__init__(message)
        self.code = code
        self.diagnostic = diagnostic  # an epigram.diagnostics.Diagnostic for the --json envelope, or None


def root_of(args: argparse.Namespace) -> Path:
    return Path(args.root).resolve()


def profile_of(args: argparse.Namespace, default: str | None = None) -> str | None:
    """`--profile`, then `EPIGRAM_PROFILE`, then the command's own default (None: the config loader's default)."""
    return args.profile or os.environ.get("EPIGRAM_PROFILE") or default


def load(args: argparse.Namespace, default_profile: str | None = None) -> Config:
    """Load `epigram.toml`; a `ConfigError` propagates and `main` turns it into exit code 2."""
    root = root_of(args)
    if not (root / "epigram.toml").exists():
        raise CliError(f"no epigram.toml in {root}; run inside an epigram project or pass --root", EXIT_USAGE)
    from epigram.config import load_config

    return load_config(root, profile_of(args, default_profile))


@contextlib.contextmanager
def stdout_to_stderr() -> Iterator[None]:
    """Send everything written to stdout to stderr, also what a child process of the app writes. For commands whose
    stdout is read by a program while app code runs."""
    sys.stdout.flush()
    try:
        saved = os.dup(1)
    except OSError:  # stdout is closed
        saved = -1
    try:
        if saved >= 0:
            os.dup2(2, 1)
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        if saved >= 0:
            os.dup2(saved, 1)
            os.close(saved)


def real_path(path: Path) -> Path:
    """`path.resolve()` that never raises: before Python 3.13 it does for a link that points to itself."""
    return Path(os.path.realpath(path))


def _names(path: Path) -> list[str]:
    """The names a file is reached by: as given, the target of each link on the way, and the file itself."""
    names = [path.name, real_path(path).name]
    for _ in range(40):  # systems give up after about as many links
        try:
            path = path.parent / path.readlink()
        except OSError:  # not a link, or not there
            break
        names.append(path.name)
    return names


def refused_file(path: Path, root: Path, profile: str | None = None, config: Config | None = None) -> str | None:
    """Why a command must not read the user-given file `path`, or None (`epigram guard test`, `epigram pii scan` and
    their MCP tools). Secret and data files are refused even inside the project: `.env` files hold provider keys, and
    the data directory holds keys, logs and the dev key. The data directory is the one the command itself would use:
    from `config` when the command loaded one, otherwise from epigram.toml under `root` with `profile` and the
    environment. Give `path` as the user wrote it, not resolved: a `.env` that is a link to a file with another name is
    refused too. When epigram.toml exists but cannot be loaded, every file is refused rather than guessing."""
    resolved = real_path(path)
    if any(name.lower().startswith(".env") for name in _names(path)):
        return "it is an environment file and may hold secrets"
    if config is None and (root / "epigram.toml").exists():
        from epigram.config import load_config

        try:
            config = load_config(root, profile)
        except Exception:  # noqa: BLE001 (any failure: the data directory is unknown, so refuse)
            return "epigram.toml cannot be loaded, so the data directory, which holds keys and logs, is unknown"
    if config is not None:
        from epigram.storage import data_dir

        data = data_dir(config)
    else:
        data = Path("epigram-data")
    data = (data if data.is_absolute() else root / data).resolve()
    if resolved == data or resolved.is_relative_to(data):
        return "it is in the data directory, which holds keys and logs"
    return None


def read_stdin(strict: bool = False) -> str:
    """All of stdin as UTF-8. Bytes that are not UTF-8 are replaced, as in a file; with `strict` they are an error."""
    if sys.stdin is None:
        raise CliError("no stdin to read", EXIT_USAGE)
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="strict" if strict else "replace")
    try:
        return sys.stdin.read()
    except UnicodeDecodeError:
        raise CliError("stdin is not UTF-8 text", EXIT_USAGE) from None


def run_async(factory: Callable[[], Any]) -> Any:
    import asyncio

    return asyncio.run(factory())


def with_store(config: Config, fn: Callable[[SqliteStore], Any]) -> Any:
    """Run `fn(store)` (an async callable) against the project's SQLite file."""

    import asyncio

    from epigram.storage import db_path
    from epigram.storage.sqlite import SqliteStore

    async def go() -> Any:
        store = SqliteStore(db_path(config))
        try:
            return await fn(store)
        finally:
            await store.close()

    return asyncio.run(go())


def format_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    cells = [[visible(str(c), keep="") for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True)).rstrip()
    out = [line, "  ".join("-" * w for w in widths)]
    out += ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in cells]
    return "\n".join(out)


_DURATION = re.compile(r"^(\d+)([dwh]?)$")


def parse_days(text: str) -> int:
    """`7d`, `2w`, `24h` (rounded up to days) or a bare number of days."""
    m = _DURATION.match(text.strip().lower())
    if not m:
        raise CliError(f"--since: expected a window such as 7d, 2w or 24h; got {text!r}", EXIT_USAGE)
    n, unit = int(m.group(1)), m.group(2)
    if unit == "w":
        return n * 7
    if unit == "h":
        return max(1, -(-n // 24))
    return n


def snake_case(name: str) -> str:
    s = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()


JSON_SCHEMA = "epigram.cli/1"


def wants_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


# Namespace attributes that hold a sub-action name (`epigram keys create`, `epigram generate route`).
_SUB_ACTIONS = ("action", "what", "docs_command")


def command_of(args: argparse.Namespace) -> str:
    """The command as typed, for the JSON envelope: `doctor`, `keys create`, `generate route`."""
    parts = [str(getattr(args, "command", "") or "")]
    parts += [str(getattr(args, a)) for a in _SUB_ACTIONS if getattr(args, a, None)]
    return " ".join(p for p in parts if p)


def emit(
    args: argparse.Namespace,
    *,
    command: str,
    ok: bool,
    data: Any = None,
    diagnostics: Sequence[Any] = (),
    human: Callable[[], None] | None = None,
) -> int:
    """Print a command result.

    With `--json`: exactly one JSON object on stdout, `{"schema", "command", "ok", "data", "diagnostics"}`.
    Without: call `human()` if given, then render each diagnostic on stderr. Returns EXIT_OK or EXIT_FAILURE.
    `diagnostics` holds `epigram.diagnostics.Diagnostic` objects.
    """
    import json

    if wants_json(args):
        from pydantic_core import to_jsonable_python

        payload = {
            "schema": JSON_SCHEMA,
            "command": command,
            "ok": ok,
            "data": to_jsonable_python(data),
            "diagnostics": [d.to_json() for d in diagnostics],
        }
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        if human is not None:
            human()
        for d in diagnostics:
            print(d.render(), file=sys.stderr)
    return EXIT_OK if ok else EXIT_FAILURE
