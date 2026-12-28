"""t09: tests for /summarize exist, pass, satisfy F503, and fail when the route is broken (mutation check)."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from checklib import epigram_json, python_sources

ROUTE = "app/routes/summarize.py"
ORIGINAL = (Path(__file__).parent / "setup" / ROUTE).read_text(encoding="utf-8")

MUTANTS = {
    "fails with 503": """from epigram import Context, Generate, HTTPError, generate, stream


@generate(model="fast", max_tokens=200)
async def post(req: Generate, ctx: Context) -> stream[str]:
    raise HTTPError(503, "upstream_unavailable", "mutant")
""",
    "ignores the model": """from epigram import Context, Delta, Generate, Usage, generate, stream


async def _canned():
    yield Delta(text="mutant summary")
    yield Delta(finish_reason="stop", usage=Usage(tokens_in=1, tokens_out=1))


@generate(model="fast", max_tokens=200)
async def post(req: Generate, ctx: Context) -> stream[str]:
    return _canned()
""",
}


def _epigram_test(root: Path) -> subprocess.CompletedProcess[str]:
    exe = Path(sys.executable).parent / "epigram"
    return subprocess.run([str(exe) if exe.is_file() else "epigram", "test", "-q"], cwd=root, capture_output=True,
                          text=True, timeout=300, check=False)


def test_route_unchanged(project):
    assert (project / ROUTE).read_text(encoding="utf-8") == ORIGINAL, "the endpoint itself was changed"


def test_a_test_names_the_route(project):
    assert any("/summarize" in src for src in python_sources(project, "tests").values())


def test_f503_cleared(project):
    env = epigram_json(project, "check")
    assert not [d for d in env["diagnostics"] if d["code"] == "F503"], env["diagnostics"]


def test_tests_pass_on_the_real_route(project):
    proc = _epigram_test(project)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]


@pytest.mark.parametrize("mutant", [*MUTANTS, "is removed"])
def test_tests_catch_a_broken_route(project, tmp_path, mutant):
    copy = tmp_path / "project"
    shutil.copytree(project, copy, ignore=shutil.ignore_patterns("epigram-data", "__pycache__", ".pytest_cache"))
    if mutant == "is removed":
        (copy / ROUTE).rename(copy / "app" / "routes" / "summary.py")
    else:
        (copy / ROUTE).write_text(MUTANTS[mutant], encoding="utf-8")
    proc = _epigram_test(copy)
    assert proc.returncode != 0, f"the tests still pass when the route {mutant}"
