"""Rules F508 and F509, the `evals` stage of `epigram check --full`, `epigram generate prompt` and `epigram generate
eval`, and the CI eval step of the chat template. Everything runs on the mock model."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from test_check import check_json, codes, epigram, new_project, write

LONG = " ".join(["word"] * 50)


def of(obj: dict, code: str) -> list[dict]:
    return [d for d in obj["diagnostics"] if d["code"] == code]


def generate(root: Path, *args: str) -> None:
    res = epigram("generate", *args, cwd=root)
    assert res.returncode == 0, res.stdout + res.stderr


def test_generate_prompt_writes_next_version(tmp_path):
    root = new_project(tmp_path)
    generate(root, "prompt", "support", "--dry-run")
    assert not (root / "prompts").exists()
    generate(root, "prompt", "support")
    v1 = root / "prompts" / "support.v1.md"
    v1.write_text(v1.read_text().replace("a few sentences", "one sentence"))
    before = v1.read_bytes()
    generate(root, "prompt", "support")
    assert v1.read_bytes() == before
    assert (root / "prompts" / "support.v2.md").read_bytes() == before
    assert epigram("generate", "prompt", "../x", cwd=root).returncode == 2


def test_generate_eval_for_prompt_and_route(tmp_path):
    root = new_project(tmp_path)
    res = epigram("generate", "eval", "nothing", cwd=root)
    assert res.returncode == 2
    assert "epigram generate prompt nothing" in res.stderr
    generate(root, "prompt", "support")
    generate(root, "eval", "support")
    generate(root, "eval", "chat")  # no prompt "chat": the route app/routes/chat.py
    assert 'route = "/chat"' in (root / "evals" / "chat.toml").read_text()
    assert epigram("generate", "eval", "chat", cwd=root).returncode == 1  # never overwritten
    for suite in ("support", "chat"):
        res = epigram("eval", suite, "--model", "mock", cwd=root)
        assert res.returncode == 0, res.stdout + res.stderr


def test_f508_prompt_without_suite(tmp_path):
    root = new_project(tmp_path)
    generate(root, "prompt", "support")
    generate(root, "prompt", "support")
    res, obj = check_json(root)
    assert res.returncode == 0
    assert [d["file"] for d in of(obj, "F508")] == ["prompts/support.v2.md"]
    generate(root, "eval", "support")
    assert "F508" not in codes(check_json(root)[1])


def test_f509_long_literal_in_route_only(tmp_path):
    root = new_project(tmp_path)
    write(root, {
        "app/routes/long.py": f'''
            """{LONG}"""

            async def get():
                """{LONG}"""
                url = "{"x" * 300}"
                return {{"a": "{LONG}", "url": url}}

            async def put(name: str):
                return f"{LONG} {{name}}"
            ''',
        "app/services/text.py": f'TEXT = "{LONG}"\n',
    })
    found = of(check_json(root)[1], "F509")
    assert [(d["file"], d["line"]) for d in found] == [("app/routes/long.py", 6), ("app/routes/long.py", 9)]


def test_evals_stage_parses_without_running(tmp_path):
    root = new_project(tmp_path)
    write(root, {
        "evals/bad.toml": 'prompt = "support"\nmodel = "fast"\n[[cases]]\nexpect = [{ scorer = "nope", value = "x" }]\n',
        "evals/ghost.toml": 'route = "/ghost"\n[[cases]]\ninput = "hi"\nexpect = [{ scorer = "contains", value = "x" }]\n',
    })
    res, obj = check_json(root)
    assert res.returncode == 0 and "F213" not in codes(obj)  # --full only
    res, obj = check_json(root, "--full")
    assert res.returncode == 1
    assert sorted(d["file"] for d in of(obj, "F213")) == ["evals/bad.toml", "evals/ghost.toml"]
    assert {s["name"]: s["status"] for s in obj["data"]["stages"]}["evals"] == "failed"


def test_evals_stage_runs_suites_on_mock_when_enabled(tmp_path):
    root = new_project(tmp_path)
    generate(root, "prompt", "support")
    generate(root, "eval", "support")
    generate(root, "eval", "chat")
    write(root, {
        "evals/judged.toml": '''
            route = "/chat"
            judge_model = "fast"
            [[cases]]
            input = "hi"
            expect = [{ scorer = "llm_judge", value = "Is it polite?" }]
            ''',
        "app/routes/broken.py": '''
            from epigram import Chat, Context, chat


            @chat(model="fast")
            async def post(req: Chat, ctx: Context) -> str:
                raise RuntimeError("boom")
            ''',
        "evals/broken.toml": '''
            route = "/broken"
            [[cases]]
            input = "hi"
            expect = [{ scorer = "contains", value = "x" }]
            ''',
    })
    res, obj = check_json(root, "--full")
    assert "F605" not in codes(obj)  # [check] eval is off by default: nothing runs
    toml = root / "epigram.toml"
    toml.write_text(toml.read_text() + "\n[check]\neval = true\n")
    res, obj = check_json(root, "--full")
    assert [d["file"] for d in of(obj, "F605")] == ["evals/broken.toml"], res.stdout
    assert "F213" not in codes(obj)
    assert not (root / "epigram-data").exists()
    assert not (root / ".epigram" / "evals").exists()


def test_chat_template_ci_eval_step(tmp_path):
    root = new_project(tmp_path)
    text = (root / ".github" / "workflows" / "eval.yml").read_text()
    assert 'epigram eval "$name" --baseline-file "evals/baseline/$name.json"' in text
    assert "{{" not in text


def test_chat_template_ci_check_step(tmp_path):
    """The step passes in a new project, as CI runs it, and fails when a test fails or the prod profile is broken."""
    root = new_project(tmp_path)
    lines = (root / ".github" / "workflows" / "eval.yml").read_text().splitlines()
    command = lines[lines.index("      - name: epigram check") + 1].strip().removeprefix("run: epigram ").split()
    assert command == ["check", "--full", "--profile", "prod"]
    argv = [str(Path(sys.executable).parent / "epigram"), *command]

    def run():
        return subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False, timeout=120)

    ok = run()
    assert ok.returncode == 0, ok.stdout + ok.stderr
    extra = root / "tests" / "test_extra.py"
    extra.write_text("def test_breaks():\n    assert False\n")
    toml = root / "epigram.toml"
    clean = toml.read_text()
    for check in ("", '\n[check]\ndisable = ["F601"]\n', '\n[check]\nseverity = { F601 = "info" }\n'):
        toml.write_text(clean + check)
        failed = run()
        assert failed.returncode == 1 and "error F601" in failed.stderr, failed.stdout + failed.stderr
        assert ("has no effect" in failed.stderr) == bool(check)
    extra.unlink()
    toml.write_text(clean + '\n[profile.prod.server]\nprot = 1\n')
    broken = run()
    assert broken.returncode == 1 and "F101" in broken.stderr, broken.stdout + broken.stderr


def test_chat_template_ci_installs_epigram_from_its_release_only(tmp_path):
    """No step may look for epigram on a package index, where the name does not belong to this project."""
    text = (new_project(tmp_path) / ".github" / "workflows" / "eval.yml").read_text()
    assert text.count("pip download --no-deps --no-index") == 2 == text.count("pip install epigram-package/*.whl")
    assert "pip install \"epigram" not in text and "pip install epigram=" not in text


def test_chat_template_ci_guard_step(tmp_path):
    """The step passes in a new project, as CI runs it, and fails when the guards are turned down."""
    root = new_project(tmp_path)
    lines = (root / ".github" / "workflows" / "eval.yml").read_text().splitlines()
    at = lines.index("      - name: epigram guard eval")
    command = lines[at + 1].strip().removeprefix("run: epigram ").split()
    assert command[:2] == ["guard", "eval"] and "--classifier" not in command
    argv = [str(Path(sys.executable).parent / "epigram"), *command]
    ok = subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False, timeout=120)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    toml = root / "epigram.toml"
    toml.write_text(toml.read_text() + '\n[guard]\ninjection = "off"\nimages = "allow"\n')
    worse = subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False, timeout=120)
    assert worse.returncode == 1 and "F607" in worse.stderr, worse.stdout + worse.stderr
