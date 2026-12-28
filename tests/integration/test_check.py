"""`epigram check` engine and stages, run as a subprocess against real projects."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from epigram.cli.cmd_new import TEMPLATES
from epigram.cli.main import main

EPIGRAM = str(Path(sys.executable).parent / "epigram")
STAGES = ["config", "discovery", "api", "rules", "policy", "models", "evals", "types", "tests"]


def epigram(*args: str, cwd: Path, stdin: str | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=env or dict(os.environ), capture_output=True,
                          text=True, input=stdin if stdin is not None else "", timeout=180)


def new_project(tmp_path: Path, template: str = "chat", name: str = "proj") -> Path:
    root = tmp_path / name
    res = epigram("new", str(root), "--template", template, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    return root


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")


def check_json(root: Path, *args: str) -> tuple[subprocess.CompletedProcess, dict]:
    res = epigram("check", *args, "--json", cwd=root)
    assert res.stdout.count("\n") == 1, res.stdout + res.stderr
    return res, json.loads(res.stdout)


def codes(obj: dict) -> set[str]:
    return {d["code"] for d in obj["diagnostics"]}


@pytest.mark.parametrize("template", TEMPLATES)
def test_clean_template_passes(template, tmp_path):
    root = new_project(tmp_path, template)
    res, obj = check_json(root)
    assert res.returncode == 0, res.stdout + res.stderr
    bad = [d for d in obj["diagnostics"] if d["severity"] in ("error", "warning")]
    assert bad == [], bad
    assert obj["ok"] is True


CONFIG_BAD = """
edition = "2026"

[sevrer]
port = 1

[models.fast]
provider = "mock"
"""

SCENARIOS: dict[str, tuple[dict[str, str], set[str]]] = {
    # Every config problem is reported, not only the first one.
    "config": ({"epigram.toml": CONFIG_BAD}, {"F101", "F103"}),
    "discovery": (
        {
            "app/routes/orders.py": """
                async def get(when: complex):
                    return {}
                """,
            "app/services/loop.py": """
                from epigram import service


                @service
                class Alpha:
                    def __init__(self, beta: "Beta"):
                        self.beta = beta


                @service
                class Beta:
                    def __init__(self, alpha: Alpha):
                        self.alpha = alpha
                """,
            "app/routes/items/[item_id].py": """
                async def get():
                    return {}
                """,
        },
        {"F301", "F302", "F203"},
    ),
    "api": (
        {
            "app/helpers.py": """
                import epigram
                from epigram import Chta

                x = epigram.Contxt
                """,
            "app/routes/summarize.py": """
                from epigram import Context, Generate, embed, generate


                @generate(model="fsat", temprature=0.2)
                async def post(req: Generate, ctx: Context):
                    return ctx.model.complete(req.prompt)
                """,
            "app/routes/vectors.py": """
                from epigram import Context, EmbedRequest, embed


                @embed(model="fast")
                async def post(req: EmbedRequest, ctx: Context):
                    return await ctx.model.embed(req.input)
                """,
        },
        {"F401", "F402", "F403", "F404"},
    ),
    "policy": (
        {"epigram.toml.append": '\n[profile.prod.storage]\nlog_prompts = "full"\n'},
        {"F803"},
    ),
}


@pytest.mark.parametrize("stage", list(SCENARIOS))
def test_each_stage_reports_codes(stage, tmp_path):
    root = new_project(tmp_path)
    files, expected = SCENARIOS[stage]
    for rel, text in files.items():
        if rel.endswith(".append"):
            target = root / rel.removesuffix(".append")
            target.write_text(target.read_text() + text)
        else:
            write(root, {rel: text})
    res, obj = check_json(root)
    found = codes(obj)
    assert expected <= found, obj["diagnostics"]
    by_stage = {s["name"]: s["status"] for s in obj["data"]["stages"]}
    errors = any(d["severity"] == "error" for d in obj["diagnostics"])
    assert res.returncode == (1 if errors else 0)
    if stage != "policy":
        assert by_stage[stage] == "failed"
    for d in obj["diagnostics"]:
        if d["code"] in expected and d["code"] not in ("F101", "F103", "F302", "F803"):
            assert d["file"] and d["file"].startswith("app/"), d
    if stage == "api":
        assert {d["hint"] for d in obj["diagnostics"] if d["code"] == "F401"} == {
            "did you mean 'Chat'?", "did you mean 'Context'?"
        }
        assert {d["hint"] for d in obj["diagnostics"] if d["code"] == "F402"} == {"did you mean 'temperature'?"}
        assert {d["hint"] for d in obj["diagnostics"] if d["code"] == "F403"} == {"did you mean 'fast'?"}


GUARDED = """
from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.input(mode="observe")
@guard.output(moderation="block")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""
GUARD_TOML = """
[providers.safe]
base_url = "http://127.0.0.1:9/v1"
protocol = "http"

[models.safety]
provider = "safe"
endpoint = "/check"
price_per_call = 0.0

[guard.classifier]
model = "safety"
format = "scores"
"""


def test_guard_decorators_are_checked_with_the_config(tmp_path):
    """F808 needs the profile, F409 for moderation and F410 need the [guard] table."""
    root = new_project(tmp_path)
    write(root, {"app/routes/guarded.py": GUARDED})
    toml = (root / "epigram.toml").read_text()
    _, obj = check_json(root)
    assert "F410" in codes(obj)
    (root / "epigram.toml").write_text(toml + GUARD_TOML)
    _, dev = check_json(root)
    _, prod = check_json(root, "--profile", "prod")
    assert {"F409"} == codes(dev) & {"F409", "F410", "F808"} and {"F409", "F808"} == codes(prod) & {"F409", "F410", "F808"}


def test_f203_names_the_untaken_path_parameter(tmp_path):
    root = new_project(tmp_path, template="minimal")
    write(root, {
        "app/routes/shops/[shop_id]/items/[item_id].py": """
            async def get(item_id: int):
                return {"item": item_id}
            """,
        "app/routes/ok/[name].py": """
            async def get(name: str):
                return {"name": name}
            """,
    })
    res, obj = check_json(root)
    f203 = [d for d in obj["diagnostics"] if d["code"] == "F203"]
    assert res.returncode == 1 and len(f203) == 1, obj["diagnostics"]
    assert "'shop_id'" in f203[0]["message"] and "'item_id'" not in f203[0]["message"]
    assert f203[0]["file"] == "app/routes/shops/[shop_id]/items/[item_id].py"


def test_paths_scope(tmp_path):
    root = new_project(tmp_path)
    write(root, {"app/a.py": "from epigram import Chta\n", "app/b.py": "from epigram import Contxt\n"})
    text = (root / "epigram.toml").read_text().replace('edition = "2026"\n', "")
    (root / "epigram.toml").write_text(text)  # F110: config always runs on the whole project

    _, whole = check_json(root)
    assert {d["file"] for d in whole["diagnostics"] if d["code"] == "F401"} == {"app/a.py", "app/b.py"}

    res, scoped = check_json(root, "app/a.py")
    assert res.returncode == 1
    assert {d["file"] for d in scoped["diagnostics"] if d["code"] == "F401"} == {"app/a.py"}
    assert "F110" in codes(scoped)

    _, by_dir = check_json(root, "app/routes")
    assert "F401" not in codes(by_dir) and "F110" in codes(by_dir)

    res = epigram("check", "nope.py", cwd=root)
    assert res.returncode == 2 and "no such file" in res.stderr


def test_hook_post_reads_stdin(tmp_path):
    root = new_project(tmp_path)
    write(root, {"app/a.py": "from epigram import Chta\n", "app/b.py": "from epigram import Contxt\n"})

    def hook(file_path: str) -> subprocess.CompletedProcess:
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Edit", "cwd": str(root),
                   "tool_input": {"file_path": file_path}}
        return epigram("check", "--hook", "post", cwd=root, stdin=json.dumps(payload))

    res = hook(str(root / "app" / "a.py"))
    assert res.returncode == 2, res.stderr
    assert "app/a.py:1: error F401" in res.stderr and "app/b.py" not in res.stderr
    assert res.stdout == ""

    clean = hook(str(root / "app" / "routes" / "chat.py"))
    assert clean.returncode == 0 and clean.stderr == ""

    outside = tmp_path / "elsewhere.py"
    outside.write_text("from epigram import Nope\n")
    assert hook(str(outside)).returncode == 0
    assert hook(str(root / "README.md")).returncode == 0
    assert hook("app/a.py").returncode == 2  # relative to the payload's cwd

    # An epigram.toml edit checks the whole project.
    res = hook(str(root / "epigram.toml"))
    assert res.returncode == 2 and "app/a.py" in res.stderr and "app/b.py" in res.stderr

    # pre is reserved: like post without a file.
    assert epigram("check", "--hook", "pre", cwd=root, stdin="").returncode == 2


FAILING_TEST = """
import pytest

pytestmark = pytest.mark.anyio


async def test_passes(client):
    assert (await client.get("/healthz")).status_code == 200


async def test_breaks(client):
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.json()["text"] == "something else"
"""


def test_hook_stop_no_loop(tmp_path):
    root = new_project(tmp_path)
    write(root, {"tests/test_extra.py": FAILING_TEST})

    first = epigram("check", "--hook", "stop", cwd=root, stdin=json.dumps({"stop_hook_active": False}))
    assert first.returncode == 2, first.stderr
    assert "F601" in first.stderr and "tests/test_extra.py::test_breaks" in first.stderr

    again = epigram("check", "--hook", "stop", cwd=root, stdin=json.dumps({"stop_hook_active": True}))
    assert again.returncode == 0
    assert "1 error(s) still open" in again.stderr

    (root / "tests" / "test_extra.py").unlink()
    assert epigram("check", "--hook", "stop", cwd=root, stdin="{}").returncode == 0


def test_full_runs_tests(tmp_path):
    root = new_project(tmp_path)
    write(root, {"tests/test_extra.py": FAILING_TEST})

    res, obj = check_json(root)  # default: no tests
    assert res.returncode == 0 and "F601" not in codes(obj)

    res, obj = check_json(root, "--full")
    assert res.returncode == 1
    [failure] = [d for d in obj["diagnostics"] if d["code"] == "F601"]
    assert failure["message"].startswith("test failed: tests/test_extra.py::test_breaks")
    assert failure["file"] == "tests/test_extra.py" and failure["line"] == 10
    status = {s["name"]: s["status"] for s in obj["data"]["stages"]}
    assert status["tests"] == "failed"
    if status["types"] == "skipped":
        assert "F603" in codes(obj)


def test_types_stage_uses_pyright(tmp_path):
    root = new_project(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    report = {"generalDiagnostics": [
        {"file": str(root / "app" / "routes" / "chat.py"), "severity": "error", "message": "bad type\nmore",
         "rule": "reportGeneralTypeIssues", "range": {"start": {"line": 4, "character": 0}}},
        {"file": str(root / "app" / "routes" / "chat.py"), "severity": "warning", "message": "ignored",
         "range": {"start": {"line": 1, "character": 0}}},
    ]}
    fake = bin_dir / "pyright"
    fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(report)}\nEOF\n")
    fake.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    res = epigram("check", "--full", "--json", cwd=root, env=env)
    obj = json.loads(res.stdout)
    [d] = [d for d in obj["diagnostics"] if d["code"] == "F602"]
    assert d["file"] == "app/routes/chat.py" and d["line"] == 5
    assert d["message"] == "bad type [reportGeneralTypeIssues]"
    assert res.returncode == 1


def test_json_shape(tmp_path):
    root = new_project(tmp_path)
    res, obj = check_json(root)
    assert set(obj) == {"schema", "command", "ok", "data", "diagnostics"}
    assert obj["command"] == "check" and obj["schema"] == "epigram.cli/1"
    assert set(obj["data"]) == {"stages", "counts"}
    assert [s["name"] for s in obj["data"]["stages"]] == STAGES
    for s in obj["data"]["stages"]:
        assert set(s) == {"name", "status", "duration_ms"}
        assert s["status"] in ("ok", "failed", "skipped")
        assert isinstance(s["duration_ms"], (int, float))
    assert {s["name"] for s in obj["data"]["stages"] if s["status"] == "skipped"} == {"models", "evals", "types", "tests"}
    assert obj["data"]["counts"] == {"error": 0, "warning": 0, "info": 0}

    write(root, {"app/a.py": "from epigram import Chta\n"})
    res, obj = check_json(root)
    assert res.returncode == 1 and obj["ok"] is False
    assert obj["data"]["counts"]["error"] == 1
    [d] = obj["diagnostics"]
    assert set(d) == {"code", "severity", "message", "file", "line", "hint", "docs"}
    assert d == {
        "code": "F401", "severity": "error", "message": "epigram has no public name 'Chta'", "file": "app/a.py",
        "line": 1, "hint": "did you mean 'Chat'?", "docs": "api-reference/diagnostics.md#f401",
    }

    # Human output: the stage table on stdout, diagnostics on stderr.
    res = epigram("check", cwd=root)
    assert res.returncode == 1 and "STAGE" in res.stdout and "app/a.py:1: error F401" in res.stderr

    res, obj = check_json(root, "--owned")
    assert res.returncode == 0 and obj["data"] == {"ledger": []}
    assert "no owned customizations" in epigram("check", "--owned", cwd=root).stdout


def test_hook_post_grok_shape(tmp_path):
    root = new_project(tmp_path)
    write(root, {"app/a.py": "from epigram import Chta\n", "app/b.py": "from epigram import Contxt\n"})
    # Grok Build afterFileEdit: top-level absolute `file_path` plus `edits`, no `tool_input`.
    payload = {"hook_event_name": "afterFileEdit", "file_path": str(root / "app" / "a.py"),
               "edits": [{"old_string": "x", "new_string": "y"}]}
    res = epigram("check", "--hook", "post", cwd=root, stdin=json.dumps(payload))
    assert res.returncode == 0, res.stderr
    assert "app/a.py:1: error F401" in res.stderr and "app/b.py" not in res.stderr
    assert res.stdout == ""
    other = {**payload, "file_path": str(root / "README.md")}
    assert epigram("check", "--hook", "post", cwd=root, stdin=json.dumps(other)).stderr == ""


def test_hook_stop_grok_followup_once(tmp_path):
    root = new_project(tmp_path)
    write(root, {"tests/test_extra.py": FAILING_TEST})

    first = epigram("check", "--hook", "stop", cwd=root,
                    stdin=json.dumps({"status": "completed", "loop_count": 0}))
    assert first.returncode == 0, first.stderr
    message = json.loads(first.stdout)["followup_message"]
    assert "F601" in message and "tests/test_extra.py::test_breaks" in message

    again = epigram("check", "--hook", "stop", cwd=root,
                    stdin=json.dumps({"status": "completed", "loop_count": 1}))
    assert again.returncode == 0 and again.stdout == ""
    aborted = epigram("check", "--hook", "stop", cwd=root, stdin=json.dumps({"status": "aborted", "loop_count": 0}))
    assert aborted.returncode == 0 and aborted.stdout == ""

    (root / "tests" / "test_extra.py").unlink()
    clean = epigram("check", "--hook", "stop", cwd=root, stdin=json.dumps({"status": "completed", "loop_count": 0}))
    assert clean.returncode == 0 and clean.stdout == ""


# -- hook root resolution (a hook never loops and never exits 2 for usage errors) ----------
def test_hook_stop_outside_root_no_loop(tmp_path):
    root = new_project(tmp_path)
    write(root, {"tests/test_extra.py": FAILING_TEST})
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    # The agent cd'd into app/: stop_hook_active true must always let Claude stop.
    active = epigram("check", "--hook", "stop", cwd=root / "app", env=env, stdin=json.dumps({"stop_hook_active": True}))
    assert active.returncode == 0, active.stderr
    # From a subdirectory the project is still found (walk up), so the first stop blocks for real.
    first = epigram("check", "--hook", "stop", cwd=root / "app", env=env, stdin=json.dumps({"stop_hook_active": False}))
    assert first.returncode == 2 and "tests/test_extra.py::test_breaks" in first.stderr, first.stderr
    # No project anywhere: a note, exit 0, whatever the payload says.
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir()
    for payload in ({"stop_hook_active": True}, {"stop_hook_active": False}, {}):
        res = epigram("check", "--hook", "stop", cwd=nowhere, env=env, stdin=json.dumps(payload))
        assert res.returncode == 0 and "no epigram.toml" in res.stderr, (payload, res.stderr)
    # $CLAUDE_PROJECT_DIR is used when the cwd is outside the project.
    via_env = epigram("check", "--hook", "stop", cwd=nowhere, env={**env, "CLAUDE_PROJECT_DIR": str(root)},
                      stdin=json.dumps({"stop_hook_active": False}))
    assert via_env.returncode == 2 and "test_breaks" in via_env.stderr, via_env.stderr


def test_hook_post_from_subdir_finds_root(tmp_path):
    root = new_project(tmp_path, name="my proj")  # a space in the path
    write(root, {"app/a.py": "from epigram import Chta\n"})
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    payload = {"hook_event_name": "PostToolUse", "tool_name": "Edit", "cwd": str(root / "app"),
               "tool_input": {"file_path": "a.py"}}  # relative to the payload cwd
    res = epigram("check", "--hook", "post", cwd=root / "app", env=env, stdin=json.dumps(payload))
    assert res.returncode == 2 and "app/a.py:1: error F401" in res.stderr, res.stderr
    # The kit's hook command, run through a shell exactly as written in settings.json (quoted $CLAUDE_PROJECT_DIR).
    kit = Path(__file__).resolve().parents[2] / "python/epigram/agentkit/kits/claude/dot_claude/settings.json"
    command = json.loads(kit.read_text())["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    assert '--root "$CLAUDE_PROJECT_DIR"' in command
    shell_env = {**env, "CLAUDE_PROJECT_DIR": str(root), "PATH": f"{Path(EPIGRAM).parent}{os.pathsep}{env['PATH']}"}
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    payload["cwd"] = str(outside)
    payload["tool_input"] = {"file_path": str(root / "app" / "a.py")}
    res = subprocess.run(command, shell=True, cwd=outside, env=shell_env, input=json.dumps(payload),
                         capture_output=True, text=True, timeout=180, check=False)
    assert res.returncode == 2 and "app/a.py:1: error F401" in res.stderr, res.stderr


def test_hook_mode_never_exits_2_on_usage_error(tmp_path):
    root = new_project(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    stdin = json.dumps({"stop_hook_active": False})
    for argv in (("check", "--hook", "stop", "--bogus"), ("check", "--hook=nope"), ("check", "--hook", "post", "-z"),
                 ("check", "--root", str(tmp_path / "missing"), "--hook", "post")):
        res = epigram(*argv, cwd=tmp_path, env=env, stdin=stdin)
        assert res.returncode == 0, (argv, res.stderr)
        assert res.stderr, argv  # the reason is on stderr
    # A broken epigram.toml is a real check result (a diagnostic Claude should fix), not a usage error: it still blocks.
    (root / "epigram.toml").write_text("edition = \n", encoding="utf-8")
    res = epigram("check", "--hook", "post", cwd=root, env=env, stdin="{}")
    assert res.returncode == 2 and "epigram.toml" in res.stderr, res.stderr
    # Outside hook mode the usage exit code is unchanged.
    assert epigram("check", "--bogus", cwd=root, env=env).returncode == 2


def test_missing_pytest_says_so(tmp_path, monkeypatch, capsys):
    root = tmp_path / "proj"
    assert main(["new", str(root), "--agent", "none"]) == 0
    monkeypatch.setattr("epigram.cli.cmd_test.has_pytest", lambda: False)
    capsys.readouterr()
    assert main(["test", "--root", str(root)]) == 1
    assert "pip install pytest" in capsys.readouterr().err
    assert main(["check", "--full", "--root", str(root)]) == 1
    assert "error F601: pytest is not installed" in capsys.readouterr().err
