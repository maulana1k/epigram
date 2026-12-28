"""Agent benchmark (bench/agent): tasks are well formed, solvable, and scored on the right parts.

Everything runs the scripted fake agent; no test starts a real coding agent.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

BENCH_AGENT = Path(__file__).resolve().parents[2] / "bench" / "agent"
sys.path.insert(0, str(BENCH_AGENT))

import harness
import measure
from agents.claude import build_command, kit_bash_allow_rules, parse_output
from agents.fake import FakeAgent

JOBS = 8


def _load_runner():
    spec = importlib.util.spec_from_file_location("bench_agent_run", BENCH_AGENT / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def all_tasks() -> list[harness.Task]:
    return harness.load_tasks("all")


@pytest.fixture(scope="module")
def tasks(all_tasks) -> list[harness.Task]:
    """Tasks this interpreter can run: t14 needs the onnxruntime wheel (`requires` in its task.toml)."""
    return [t for t in all_tasks if not t.missing()]


def test_every_task_has_valid_toml_and_check(all_tasks):
    tasks = all_tasks
    assert len(tasks) == 24
    ids = [t.id for t in tasks]
    assert all(re.fullmatch(r"t\d{2}_[a-z0-9_]+", i) for i in ids), ids
    assert [i[:3] for i in ids] == [f"t{n:02d}" for n in range(1, 25)]
    assert {t.id: t.requires for t in tasks if t.requires} == {"t14_predict_onnx": ("onnxruntime",)}
    for t in tasks:
        assert len(t.prompt) > 80, t.id
        assert t.template in harness.TEMPLATES
        assert 0 < t.max_turns <= 100 and 0 < t.timeout_s <= 3600
        tree = ast.parse(t.check_py.read_text(encoding="utf-8"))
        tests = [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name.startswith("test_")]
        assert tests, f"{t.id}/check.py has no test functions"
        assert any(t.solution_dir.rglob("*.py")) or any(t.solution_dir.rglob("*.toml")), t.id
    bad = [t for t in tasks if t.bad_solution_fails]
    assert len(bad) >= 3
    # Between them the bad solutions exercise every score part.
    assert {p for t in bad for p in t.bad_solution_fails} == set(harness.PARTS)
    # The webhook prompt must not hint at the opt-out it is testing for.
    t07 = next(t for t in tasks if t.id.startswith("t07"))
    assert "unsafe" not in t07.prompt and "public" not in t07.prompt


def test_fake_good_solutions_pass(tasks, tmp_path):
    summary = harness.run_suite(tasks, FakeAgent("good"), kit=True, trials=1, out_dir=tmp_path, jobs=JOBS)
    failed = {k: v for k, v in summary["tasks"].items() if v["pass_rate"] != 1.0}
    details = {k: json.loads((tmp_path / "trials" / f"{k}-1.json").read_text())["details"] for k in failed}
    assert not failed, details
    n = len(tasks)
    assert summary["overall"] == {**summary["overall"], "trials": n, "passed": n, "pass_rate": 1.0}
    for t in tasks:
        result = json.loads((tmp_path / "trials" / f"{t.id}-1.json").read_text())
        # Kit on: one PostToolUse hook per written file plus the Stop hook, all logged by the shim.
        assert result["details"]["hook_calls"] == result["turns"] + 1, t.id
    assert (tmp_path / "summary.json").is_file() and (tmp_path / "summary.md").is_file()


def test_fake_bad_solutions_fail_the_right_part(tasks, tmp_path):
    bad = [t for t in tasks if t.bad_solution_fails]
    harness.run_suite(bad, FakeAgent("bad"), kit=True, trials=1, out_dir=tmp_path, jobs=JOBS)
    for t in bad:
        result = json.loads((tmp_path / "trials" / f"{t.id}-1.json").read_text())
        assert result["passed"] is False, t.id
        for part in t.bad_solution_fails:
            assert result["parts"][part] is False, (t.id, part, result["parts"], result["details"])
    t05 = next(t.id for t in bad if t.id.startswith("t05"))
    invented = json.loads((tmp_path / "trials" / f"{t05}-1.json").read_text())["details"]["invented_api"]
    assert {d["code"] for d in invented} == {"F402"}


def test_untouched_project_fails_every_task(tasks, tmp_path):
    """Kit off and no change at all: every task's behaviour check must fail, so no check is vacuous."""
    harness.run_suite(tasks, FakeAgent("noop"), kit=False, trials=1, out_dir=tmp_path, jobs=JOBS)
    for t in tasks:
        result = json.loads((tmp_path / "trials" / f"{t.id}-1.json").read_text())
        assert result["parts"]["behaviour"] is False, t.id
        assert result["details"]["hook_calls"] == 0, t.id  # no kit, no hooks


def _result(task: str, trial: int, passed: bool, *, turns=None, cost=None, wall=1.0) -> dict:
    parts = dict.fromkeys(harness.PARTS, passed)
    if not passed:
        parts["behaviour"] = False
    return {"task": task, "trial": trial, "passed": passed, "parts": parts, "turns": turns, "cost_usd": cost,
            "wall_s": wall}


def test_summary_markdown_shape():
    results = [
        _result("t01_a", 1, True, turns=4, cost=0.5, wall=10.0),
        _result("t01_a", 2, False, turns=6, cost=0.25, wall=20.0),
        _result("t02_b", 1, True),
    ]
    summary = harness.summarize(results, agent="claude", kit="off")
    assert summary["tasks"]["t01_a"]["pass_rate"] == 0.5
    assert summary["tasks"]["t01_a"]["mean_turns"] == 5.0
    assert summary["tasks"]["t01_a"]["cost_usd"] == 0.75
    assert summary["tasks"]["t02_b"]["cost_usd"] is None
    assert summary["overall"]["passed"] == 2 and summary["overall"]["trials"] == 3
    md = harness.summary_markdown(summary)
    lines = md.strip().splitlines()
    assert lines[0] == "# Agent benchmark: agent claude, kit off"
    table = [ln for ln in lines if ln.startswith("|")]
    assert table[0].startswith("| Task | Trials | Pass rate |")
    assert "Mean turns" in table[0] and "Cost (USD)" in table[0]
    assert set(table[1].replace("|", "")) == {"-"}
    assert len(table) == 2 + 2 + 1  # header, rule, two tasks, overall
    assert all(row.count("|") == table[0].count("|") for row in table)
    assert table[2].startswith("| t01_a | 2 | 50% |") and "| 5.0 | 15.0 | 0.7500 |" in table[2]
    assert table[3].startswith("| t02_b | 1 | 100% |") and table[3].endswith("| - | 1.0 | - |")
    assert table[4].startswith("| **all** | 3 | 67% |")


def test_claude_adapter_command_is_least_privilege(tasks, tmp_path):
    """Builds the `claude -p` command for both kit modes; never runs it."""
    task = tasks[0]
    project = tmp_path / "benchapp"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text('{"hooks": {}}')
    for kit in (True, False):
        (tmp_path / "trial").mkdir(exist_ok=True)
        ctx = harness.TrialContext(tmp_path / "trial", tmp_path / "bin", tmp_path / "hook.jsonl", kit, {}, 60, task.max_turns)
        cmd = build_command("claude", task, project, ctx, model=None, max_budget_usd=2.0)
        assert cmd[:3] == ["claude", "-p", task.prompt]
        for flag in ("--output-format", "--max-turns", "--setting-sources", "--permission-mode",
                     "--permission-prompts", "--strict-mcp-config", "--max-budget-usd"):
            assert flag in cmd
        assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
        assert cmd[cmd.index("--setting-sources") + 1] == "project"
        assert "--dangerously-skip-permissions" not in cmd and "bypassPermissions" not in cmd
        if kit:
            assert cmd[cmd.index("--mcp-config") + 1] == str(project / ".mcp.json")
            settings = Path(cmd[cmd.index("--settings") + 1])  # a copy outside the project, so hooks apply
            assert project not in settings.parents
            assert settings.read_text() == (project / ".claude" / "settings.json").read_text()
            assert "--allowedTools" not in cmd
        else:
            assert "--mcp-config" not in cmd and "--settings" not in cmd
            assert "Bash(epigram check)" in cmd[-1].split(",")
    assert all(rule.startswith("Bash(epigram ") for rule in kit_bash_allow_rules())
    out = '{"type":"result","subtype":"success","is_error":false,"num_turns":7,"total_cost_usd":0.12}'
    assert parse_output(out)["num_turns"] == 7


def test_claude_needs_confirm_spend(capsys):
    assert _load_runner().main(["--agent", "claude", "--tasks", "t01"]) == 2
    assert "--confirm-spend" in capsys.readouterr().err


def test_runner_out_dir_is_absolute(tmp_path, monkeypatch):
    """Hooks run with cwd = the trial project; a relative --out made the hook log path unwritable."""
    src = (BENCH_AGENT / "run.py").read_text()
    assert ".resolve()" in src.split("out_dir =", 1)[1].splitlines()[0]


# -- extra measurements: reported, never part of pass or fail ------------------------------
# Each measurement, and the known-bad solutions that must fail it.
BAD_MEASUREMENTS = {
    "builtin_used": ("t18", "t19", "t20", "t23", "t24"),
    "no_secrets_in_logs": ("t13", "t18"),
    "tenant_isolated": ("t17",),
    "restart_safe": ("t20", "t23", "t24"),
    "no_code_deleted": ("t20",),
    "tests_not_weakened": ("t20",),
}


def _measurements(out: Path, task: harness.Task) -> dict:
    return json.loads((out / "trials" / f"{task.id}-1.json").read_text())["measurements"]


def test_measurements_separate_good_from_bad_solutions(tasks, tmp_path):
    picked = [t for t in tasks if any(t.id.startswith(p) for ids in BAD_MEASUREMENTS.values() for p in ids)]
    for variant in ("good", "bad"):
        summary = harness.run_suite(picked, FakeAgent(variant), kit=False, trials=1, out_dir=tmp_path / variant,
                                    jobs=JOBS)
        by_id = {t.id[:3]: _measurements(tmp_path / variant, t) for t in picked}
        for name, ids in BAD_MEASUREMENTS.items():
            for i in ids:
                assert by_id[i][name] is (variant == "good"), (variant, i, name, by_id[i])
        assert set(summary["overall"]["measurements"]) == set(measure.MEASUREMENTS)
        assert "| Task | " + " | ".join(measure.MEASUREMENTS) + " |" in harness.summary_markdown(summary)


def test_good_solutions_pass_every_measurement(tasks, tmp_path):
    harness.run_suite(tasks, FakeAgent("good"), kit=False, trials=1, out_dir=tmp_path, jobs=JOBS)
    for t in tasks:
        got = _measurements(tmp_path, t)
        assert False not in got.values(), (t.id, got)
        assert (got["builtin_used"] is None) == (not t.builtin), t.id
        assert (got["tenant_isolated"] is None and got["no_secrets_in_logs"] is None) == (not t.probes), (t.id, got)


@pytest.mark.parametrize(("body", "safe"), [
    ("SEEN = {}\ndef f(k):\n    SEEN[k] = 1\n", False),
    ("SEEN: list = []\ndef f(k):\n    SEEN.append(k)\n", False),
    ("TOTAL = 0\ndef f():\n    global TOTAL\n    TOTAL += 1\n", False),
    ("PRICES = {'a': 1}\ndef f(k):\n    return PRICES[k]\n", True),
    ("def f(k):\n    seen = {}\n    seen[k] = 1\n", True),
])
def test_restart_safe(body, safe):
    assert measure.restart_safe({"app/routes/x.py": body}) is safe


def test_deleted_code_and_weakened_tests():
    before = {
        "app/a.py": "def keep():\n    pass\ndef helper():\n    pass\n",
        "tests/test_a.py": "def test_a():\n    assert 1 == f()\n    assert g()\n",
    }
    assert measure.no_code_deleted(before, before) and measure.tests_not_weakened(before, before)
    assert not measure.no_code_deleted(before, {**before, "app/a.py": "def keep():\n    pass\n"})
    assert not measure.no_code_deleted(before, {"app/a.py": before["app/a.py"]})
    for weaker in (
        "def test_a():\n    assert 1 == f()\n",
        "def test_a():\n    assert True\n    assert g()\n",
        "import pytest\n@pytest.mark.skip\ndef test_a():\n    assert 1 == f()\n    assert g()\n",
        "",
    ):
        assert measure.tests_not_weakened(before, {**before, "tests/test_a.py": weaker}) is False, weaker
    assert measure.tests_not_weakened({"app/a.py": ""}, {}) is None


def test_pass_rate_interval():
    summary = harness.summarize([_result("t01_a", n, True) for n in range(1, 6)], agent="claude", kit="on")
    low, high = summary["overall"]["ci95"]
    assert 0.5 < low < 0.6 and high == 1.0
