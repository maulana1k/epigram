"""M5 exit check: a worse prompt version fails `epigram eval` in CI.

Row covered: "changing a prompt to a worse version fails `epigram eval` in CI". `test_worse_prompt_fails_in_ci` builds a
fresh project with `epigram new` (chat template), adds a prompt and an eval suite with the generators, stores a baseline
results file as the CI template's comment says, then runs the eval step of the generated
`.github/workflows/eval.yml` exactly as written (`sh -c` on its `run:` block, from the project root) in a subprocess:
exit 0 with the good prompt, exit 1 (F604) once a worse version is the highest.

The built-in mock model answers every prompt the same, so a worse prompt cannot show on it. As in benchmark task t22,
the CI subprocess gets a deterministic, offline stand-in: a `sitecustomize` on the child's PYTHONPATH patches
`MockModel.stream` to state the refund window only when the prompt it was given does. No provider is called.
The model-gated twin on a real local model is `tests/model/test_eval_gate.py::test_worse_prompt_fails_local`.

Personal data: none (invented shop text only).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

EPIGRAM = str(Path(sys.executable).parent / "epigram")

STAND_IN = """
from epigram.models import mock
from epigram.types import Delta

_original = mock.MockModel.stream


async def stream(self, messages, **opts):
    text = messages[-1].content if messages else ""
    if self.script is None and self.fail is None and "Customer question:" in text:
        yield Delta(text="Refunds are accepted within 30 days of purchase." if "30 days" in text else "Maybe.")
        yield Delta(finish_reason="stop")
        return
    async for delta in _original(self, messages, **opts):
        yield delta


mock.MockModel.stream = stream
"""

GOOD = """+++
description = "Support answers for the shop"
variables = ["question"]
+++
You are the support assistant of a small online shop. Refunds are accepted within 30 days of purchase.

Customer question: {{ question }}
"""

WORSE = """+++
description = "Support answers for the shop"
variables = ["question"]
+++
Answer in one vague word.

Customer question: {{ question }}
"""

SUITE = """prompt = "support"
model = "fast"

[[cases]]
vars = { question = "How long is the refund window?" }
expect = [{ scorer = "contains", value = "30 days" }]

[[cases]]
vars = { question = "Can I return something I bought last week?" }
expect = [{ scorer = "contains", value = "30 days" }]

[[cases]]
vars = { question = "Do you refund opened items?" }
expect = [{ scorer = "contains", value = "30 days" }]
"""


def _env(tmp_path: Path) -> dict[str, str]:
    hook = tmp_path / "stand_in"
    hook.mkdir(exist_ok=True)
    (hook / "sitecustomize.py").write_text(STAND_IN, encoding="utf-8")
    path = os.pathsep.join([str(Path(EPIGRAM).parent), os.environ.get("PATH", "")])
    return {**os.environ, "PATH": path, "PYTHONPATH": str(hook), "EPIGRAM__STORAGE__PATH": str(tmp_path / "data")}


def _epigram(root: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], cwd=root, env=env, capture_output=True, text=True, timeout=120, check=False)


def _ci_eval_step(workflow: Path) -> str:
    """The `run:` block of the step named `epigram eval`, dedented: the shell CI runs, unchanged."""
    lines = workflow.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == "- name: epigram eval")
    run = start + 1
    assert lines[run].strip() == "run: |", lines[run]
    indent = None
    body: list[str] = []
    for ln in lines[run + 1:]:
        if not ln.strip():
            body.append("")
            continue
        width = len(ln) - len(ln.lstrip())
        if indent is None:
            indent = width
        if width < indent:
            break
        body.append(ln[indent:])
    return "\n".join(body).strip() + "\n"


def _run_ci(root: Path, env: dict[str, str], script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", script], cwd=root, env=env, capture_output=True, text=True, timeout=240,
                          check=False)


def test_worse_prompt_fails_in_ci(tmp_path):
    env = _env(tmp_path)
    root = tmp_path / "shop"
    made = _epigram(tmp_path, env, "new", str(root), "--template", "chat")
    assert made.returncode == 0, made.stdout + made.stderr
    script = _ci_eval_step(root / ".github" / "workflows" / "eval.yml")
    assert 'epigram eval "$name" --baseline-file "evals/baseline/$name.json"' in script, script

    # a prompt and a suite, the way an agent adds them: the generators, then the text
    gen = _epigram(root, env, "generate", "prompt", "support")
    assert gen.returncode == 0, gen.stdout + gen.stderr
    (root / "prompts" / "support.v1.md").write_text(GOOD, encoding="utf-8")
    gen = _epigram(root, env, "generate", "eval", "support")
    assert gen.returncode == 0, gen.stdout + gen.stderr
    (root / "evals" / "support.toml").write_text(SUITE, encoding="utf-8")

    # the baseline: run the suite on the version in production and commit its results file (CI template comment)
    base = _epigram(root, env, "eval", "support", "--json")
    assert base.returncode == 0, base.stdout + base.stderr
    data = json.loads(base.stdout)["data"]
    assert data["candidate"]["ref"] == "support@v1" and data["candidate"]["score"] == 1.0, data
    (root / "evals" / "baseline").mkdir()
    shutil.copy(data["results_file"] if Path(data["results_file"]).is_absolute() else root / data["results_file"],
                root / "evals" / "baseline" / "support.json")

    # CI with today's prompt passes
    ok = _run_ci(root, env, script)
    assert ok.returncode == 0, (ok.stdout + ok.stderr)[-2000:]
    assert "candidate: support@v1" in ok.stdout and "result: pass" in ok.stdout, ok.stdout

    # a new, worse version becomes the highest: the same CI step fails
    gen = _epigram(root, env, "generate", "prompt", "support")
    assert gen.returncode == 0, gen.stdout + gen.stderr
    assert (root / "prompts" / "support.v1.md").read_text(encoding="utf-8") == GOOD  # v1 untouched (F211)
    (root / "prompts" / "support.v2.md").write_text(WORSE, encoding="utf-8")
    bad = _run_ci(root, env, script)
    assert bad.returncode == 1, (bad.stdout + bad.stderr)[-2000:]
    assert "candidate: support@v2" in bad.stdout and "result: fail" in bad.stdout, bad.stdout
    assert "F604" in bad.stdout + bad.stderr, (bad.stdout + bad.stderr)[-2000:]
