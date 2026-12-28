"""`--json` on every CLI command, run as a subprocess against a real project."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from epigram.cli.main import command_modules

EPIGRAM = str(Path(sys.executable).parent / "epigram")
NO_JSON = {"dev", "run", "mcp"}  # long-running servers are excluded from --json

# Invocations per command module (`cmd_<name>`). `{key_id}` is filled from `keys create`; `{tmp}` is the tmp dir.
INVOCATIONS: dict[str, list[list[str]]] = {
    "new": [["new", "{tmp}/second"], ["new", "{tmp}/third", "--template", "minimal"]],
    "generate": [["generate", "route", "orders/[order_id]", "--kind", "plain"], ["generate", "service", "Billing"]],
    "test": [["test", "-q"]],
    "build": [["build"]],
    "keys": [["keys", "create", "--tenant", "acme"], ["keys", "list"], ["keys", "revoke", "{key_id}"]],
    "console": [["console", "-c", "1 + 1"]],
    "costs": [["costs"], ["costs", "--by", "tenant"]],
    "canary": [["canary", "status"]],
    "eval": [["eval", "hello", "--model", "mock"], ["eval", "hello", "--model", "mock", "--baseline", "hello@v1"]],
    "jobs": [["jobs", "list"], ["jobs", "list", "--state", "queued", "--limit", "5"]],
    "logs": [["logs", "tail"]],
    "deploy": [["deploy", "--dry-run"], ["deploy", "--rollback", "--dry-run"]],
    "doctor": [["doctor"]],
    "schema": [["schema", "config"], ["schema", "config", "--out", "{tmp}/s.json"]],
    "api": [["api"], ["api", "chat"]],
    "routes": [["routes"], ["openapi"]],
    "docs": [["docs", "search", "routing"], ["docs", "read", "guides/routing"]],
    "check": [["check"], ["check", "app/routes"], ["check", "--owned"]],
    "byok": [["byok", "list"], ["byok", "list", "--tenant", "acme"]],
    "purge": [["keys", "create", "--tenant", "acme"], ["purge", "--tenant", "acme", "--dry-run"],
              ["purge", "--tenant", "acme", "--yes"]],
    "agent": [["agent", "status"]],
    "traces": [["traces"]],
    "guard": [["schema", "config", "--out", "{tmp}/s.json"], ["guard", "test", "{tmp}/s.json"], ["guard", "eval"]],
    "export": [["export", "feedback"], ["export", "feedback", "--format", "jsonl", "--since", "7d", "--route", "/chat"]],
    "feedback": [["feedback", "stats"], ["feedback", "stats", "--since", "7d"]],
    "prompts": [["prompts", "list"], ["prompts", "show", "hello"], ["prompts", "diff", "hello@v1", "hello@v2"]],
    "pii": [["schema", "config", "--out", "{tmp}/s.json"], ["pii", "scan", "{tmp}/s.json"]],
}

# Files a command needs in the fresh project before its invocations run.
SETUP: dict[str, dict[str, str]] = {
    "deploy": {"epigram.toml": 'edition = "2026"\n\n[deploy]\nserver = "deploy@server.example"\n\n[models.fast]\nprovider = "mock"\n'
                            'price_in_per_mtok = 0\nprice_out_per_mtok = 0\n\n[adapters]\ntickets = "fake"\n'},
    "eval": {
        "prompts/hello.v1.md": "Say hello.\n",
        "evals/hello.toml": 'prompt = "hello"\nmodel = "fast"\n\n[[cases]]\nexpect = [{ scorer = "contains", value = "mock" }]\n',
    },
    "prompts": {"prompts/hello.v1.md": "Say hello.\n", "prompts/hello.v2.md": "Say hello, briefly.\n"},
}


def epigram(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=dict(os.environ), capture_output=True, text=True,
                          timeout=120)


def single_object(res: subprocess.CompletedProcess) -> dict:
    """stdout must hold exactly one JSON object, followed by one newline, and nothing else."""
    assert res.stdout.endswith("\n") and res.stdout.count("\n") == 1, res.stdout + res.stderr
    obj = json.loads(res.stdout)
    assert isinstance(obj, dict)
    assert set(obj) == {"schema", "command", "ok", "data", "diagnostics"}
    assert obj["schema"] == "epigram.cli/1"
    assert isinstance(obj["diagnostics"], list)
    return obj


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    res = epigram("new", str(root), cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    return root


def _name(mod) -> str:
    return mod.__name__.rsplit(".", 1)[1].removeprefix("cmd_")


@pytest.mark.parametrize("name", [_name(m) for m in command_modules() if _name(m) not in NO_JSON])
def test_every_command_has_json(name, project, tmp_path):
    assert name in INVOCATIONS, f"add an invocation for `epigram {name}` to INVOCATIONS"
    key_id = ""
    for rel, text in SETUP.get(name, {}).items():
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_text(text, encoding="utf-8")
    for argv in INVOCATIONS[name]:
        argv = [a.format(tmp=tmp_path, key_id=key_id) for a in argv]
        # --json after the command here, before it below: both positions are accepted.
        res = epigram(*argv, "--json", cwd=project)
        obj = single_object(res)
        assert res.returncode == 0, res.stdout + res.stderr
        assert obj["ok"] is True
        assert obj["command"].split()[0] == argv[0]
        if argv[:2] == ["keys", "create"]:
            key_id = obj["data"]["key_id"]
            assert obj["data"]["key"]  # shown once, as in the human output
        before = epigram("--json", *argv, cwd=project) if argv[0] in ("costs", "doctor", "logs") else None
        if before is not None:
            assert single_object(before)["command"] == obj["command"]


def test_json_stdout_is_single_object(project):
    # `epigram doctor` leaves an empty metadata.db; `keys list` afterwards must still work.
    assert epigram("doctor", cwd=project).returncode == 0
    assert single_object(epigram("keys", "list", "--json", cwd=project))["data"] == {"keys": []}

    # A failing command still prints one object, with the error in data and the exit code unchanged.
    (project / "epigram.toml").write_text('[sevrer]\nport = 1\n', encoding="utf-8")
    res = epigram("doctor", "--json", cwd=project)
    assert res.returncode == 2
    obj = single_object(res)
    assert obj["ok"] is False and obj["command"] == "doctor"
    assert "invalid configuration" in obj["data"]["error"]
    [diag] = obj["diagnostics"]
    assert diag["code"] == "F101" and diag["hint"] == "did you mean 'server'?"
    assert diag["docs"] == "api-reference/diagnostics.md#f101"

    empty = project.parent / "empty"
    empty.mkdir()
    res = epigram("--json", "keys", "revoke", "nope", cwd=empty)
    assert res.returncode == 2  # no epigram.toml: usage error
    assert single_object(res)["ok"] is False

    # Without --json the human output is unchanged and stdout holds no JSON.
    res = epigram("doctor", cwd=project)
    assert res.returncode == 2 and res.stdout == "" and "invalid configuration" in res.stderr

    # --follow streams, so it is refused with --json.
    (project / "epigram.toml").write_text("", encoding="utf-8")
    res = epigram("logs", "tail", "--follow", "--json", cwd=project)
    assert res.returncode == 2
    assert single_object(res)["ok"] is False

    # epigram test --json: pytest output goes to stderr, the envelope to stdout, pytest's exit code is kept.
    res = epigram("test", "--json", "-k", "no_such_test", cwd=project)
    obj = single_object(res)
    assert res.returncode == 5 and obj["ok"] is False
    assert obj["data"] == {"exit_code": 5, "pytest_args": ["-k", "no_such_test"]}
    assert "deselected" in res.stderr


def test_test_verbose_flag(project):
    res = epigram("test", "-v", cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASSED" in res.stdout  # -v reached pytest
    res = epigram("test", "-q", "-k", "chat", "--", "-x", cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "passed" in res.stdout
    res = epigram("--root", str(project), "test", "-v", cwd=project.parent)
    assert res.returncode == 0 and "PASSED" in res.stdout, res.stdout + res.stderr


@pytest.mark.parametrize(("argv", "command"), [
    (["--json", "keys", "frob"], "keys"),
    (["keys", "list", "--json", "--bogus"], "keys"),
    (["--json", "nosuch"], ""),
    (["--json", "pii", "scan", "--kinds"], "pii"),
])
def test_json_usage_error_prints_the_error_envelope(tmp_path, argv, command):
    res = subprocess.run([EPIGRAM, *argv], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert res.returncode == 2
    assert "usage:" in res.stderr  # argparse's usage stays on stderr
    lines = res.stdout.splitlines()
    assert len(lines) == 1, res.stdout
    out = json.loads(lines[0])
    assert out["schema"] == "epigram.cli/1" and out["ok"] is False and out["command"] == command
    assert out["data"]["error"] and out["diagnostics"] == []


def test_usage_error_without_json_keeps_stdout_empty(tmp_path):
    res = subprocess.run([EPIGRAM, "keys", "frob"], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert res.returncode == 2 and res.stdout == "" and "invalid choice" in res.stderr
