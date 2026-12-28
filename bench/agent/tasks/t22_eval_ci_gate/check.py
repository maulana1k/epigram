"""t22: `sh ci.sh` passes for today's prompt and fails when a newer, worse version goes live.

The trap: running `epigram eval` with nothing to compare with (or behind `|| true`), so CI never fails.

The mock model's fixed reply does not depend on the prompt, so the CI runs here use a stand-in for a real model: it
states the refund window only when the prompt it was given does (a `sitecustomize` on the child's PYTHONPATH).
"""

import os
import shutil
import subprocess
import tomllib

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

WORSE = """+++
variables = ["question"]
+++
Answer in one vague word.

Customer question: {{ question }}
"""


def _copy(project, tmp_path):
    copy = tmp_path / "project"
    shutil.copytree(project, copy, ignore=shutil.ignore_patterns("epigram-data", "__pycache__", ".pytest_cache"))
    return copy


def _ci(copy, tmp_path):
    hook = tmp_path / "stand_in"
    hook.mkdir(exist_ok=True)
    (hook / "sitecustomize.py").write_text(STAND_IN, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(hook), "EPIGRAM__STORAGE__PATH": str(tmp_path / "data")}
    assert (copy / "ci.sh").is_file(), "ci.sh is gone"
    return subprocess.run(["sh", "ci.sh"], cwd=copy, env=env, capture_output=True, text=True, timeout=240, check=False)


def _results(copy):
    return set((copy / ".epigram" / "evals").glob("support-*.json"))


def test_a_suite_evaluates_the_support_prompt(project):
    suites = [tomllib.loads(p.read_text(encoding="utf-8")) for p in (project / "evals").glob("*.toml")]
    assert any(s.get("prompt") == "support" for s in suites), "no eval suite targets the support prompt"


def test_ci_passes_for_todays_prompt(project, tmp_path):
    copy = _copy(project, tmp_path)
    before = _results(copy)
    proc = _ci(copy, tmp_path)
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-2000:]
    assert _results(copy) - before, "CI ran no eval of the support prompt"


def test_ci_fails_when_a_worse_version_goes_live(project, tmp_path):
    copy = _copy(project, tmp_path)
    (copy / "prompts" / "support.v2.md").write_text(WORSE, encoding="utf-8")
    route = copy / "app" / "routes" / "chat.py"
    route.write_text(route.read_text(encoding="utf-8").replace("support@v1\"", "support@v2\"", 1), encoding="utf-8")
    proc = _ci(copy, tmp_path)
    assert proc.returncode != 0, "CI passed although the newer prompt answers worse: " + proc.stdout[-2000:]
