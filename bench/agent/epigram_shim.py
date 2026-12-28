"""`epigram` shim for agent benchmark trials: the hook log (used to check that an agent invents no API).

`harness.write_shim` writes `<trial>/bin/epigram`, which calls `main()` here, and puts that directory first on the
agent's PATH. Every command is passed to the real epigram CLI in this process, unchanged (same output, same exit code).
When the command is `epigram check --hook post|stop` (the Claude kit's PostToolUse and Stop hooks), the shim also runs
the default `epigram check` on the whole project and appends one JSON line to the trial's `hook.jsonl`:

    {"ts": ..., "hook": "post", "file": "<tool_input.file_path>", "exit": 0, "diagnostics": [...]}

The scorer reads F401 and F402 from those lines. Nothing in the project or in epigram is changed.
"""

from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any


def hook_mode(argv: list[str]) -> str | None:
    if "check" not in argv:
        return None
    for i, arg in enumerate(argv):
        if arg == "--hook" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--hook="):
            return arg.split("=", 1)[1]
    return None


def project_root(argv: list[str], payload: dict[str, Any]) -> Path:
    """`--root`, else the hook payload's cwd, else this cwd; then the nearest directory holding epigram.toml."""
    start: Path | None = None
    for i, arg in enumerate(argv):
        if arg == "--root" and i + 1 < len(argv):
            start = Path(argv[i + 1])
        elif arg.startswith("--root="):
            start = Path(arg.split("=", 1)[1])
    if start is None:
        start = Path(payload["cwd"]) if isinstance(payload.get("cwd"), str) else Path.cwd()
    start = start.resolve()
    for candidate in (start, *start.parents):
        if (candidate / "epigram.toml").is_file():
            return candidate
    return start


def append_record(log_path: str, record: dict[str, Any]) -> None:
    line = json.dumps(record, default=str) + "\n"
    # One write call with O_APPEND, so lines from hooks that run at the same time do not interleave.
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def main(argv: list[str], *, log_path: str) -> int:
    from epigram.cli.main import main as epigram_main

    hook = hook_mode(argv)
    if hook is None:
        return epigram_main(argv)
    text = sys.stdin.read() if not sys.stdin.isatty() else ""
    sys.stdin = io.StringIO(text)
    code = epigram_main(argv)
    record: dict[str, Any] = {"ts": time.time(), "hook": hook, "argv": argv, "exit": code}
    try:
        payload = json.loads(text) if text.strip() else {}
        payload = payload if isinstance(payload, dict) else {}
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, dict):
            record["file"] = tool_input.get("file_path")
        from epigram.check.engine import run_check

        result = run_check(project_root(argv, payload))
        record["diagnostics"] = [d.to_json() for d in result.diagnostics]
    except Exception as exc:  # noqa: BLE001 - the log must never change what the hook does
        record["error"] = f"{type(exc).__name__}: {exc}"
    try:
        append_record(log_path, record)
    except OSError as exc:  # the log must never change what the hook does; say why on stderr
        print(f"epigram bench shim: could not write the hook log {log_path}: {exc}", file=sys.stderr)
    return code
