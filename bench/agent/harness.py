"""Agent benchmark harness: tasks, trials, scoring and the summary.

One trial: `epigram new` (template from task.toml, kit on or off) in a temporary directory outside this repository,
copy the task's `setup/` files over it, run the agent with cwd = the project, then score four parts:

| Part | Pass when |
|---|---|
| check | `epigram --json check --full` reports no errors at the end |
| behaviour | the task's `check.py` passes against the finished project (pytest, mock models, no network) |
| no_invented_api | no F401 or F402 during the run (hook log) nor at the end |
| no_rule_breaks | no F5xx error at the end |

A trial passes only if all four parts pass. The hook log comes from an `epigram` shim placed first on the agent's PATH
(see `epigram_shim.py`): every `epigram check --hook post|stop` the agent's hooks run also appends the project's
diagnostics to `hook.jsonl` in the trial directory. With the kit off there are no hooks, so only the final check
counts. epigram itself is not changed.

Beside the score, `measure.py` records extra measurements. They never decide pass or fail.
The summary also gives a 95% Wilson interval for each pass rate; every trial is a first attempt.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import datetime as dt
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import measure

BENCH_DIR = Path(__file__).resolve().parent
TASKS_DIR = BENCH_DIR / "tasks"
REPO_ROOT = BENCH_DIR.parent.parent
DEFAULT_RESULTS = REPO_ROOT / "bench" / "results" / "agent"

PARTS = ("check", "behaviour", "no_invented_api", "no_rule_breaks")
INVENTED_API_CODES = frozenset({"F401", "F402"})
TEMPLATES = ("chat", "minimal", "local")
PROJECT_NAME = "benchapp"
SUMMARY_SCHEMA = "epigram.bench.agent/1"
CHECK_TIMEOUT_S = 300
_REQUIRED = {"prompt": str, "template": str, "timeout_s": int, "max_turns": int}


class TaskError(ValueError):
    """A task directory that does not follow the layout."""


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    dir: Path
    title: str
    prompt: str
    template: str
    timeout_s: int
    max_turns: int
    bad_solution_fails: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()  # importable modules the task needs (for example the onnxruntime wheel)
    builtin: tuple[str, ...] = ()  # built-in feature entries, see measure.builtin_used
    probes: tuple[dict[str, str], ...] = ()  # requests sent by measure.run_probe

    def missing(self) -> list[str]:
        """The modules in `requires` that this interpreter cannot import (found with find_spec, never imported)."""
        import importlib.util

        return [m for m in self.requires if importlib.util.find_spec(m) is None]

    @property
    def check_py(self) -> Path:
        return self.dir / "check.py"

    @property
    def setup_dir(self) -> Path:
        return self.dir / "setup"

    @property
    def solution_dir(self) -> Path:
        return self.dir / "solution"

    @property
    def bad_solution_dir(self) -> Path:
        return self.dir / "bad_solution"


def load_task(task_dir: Path) -> Task:
    path = task_dir / "task.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise TaskError(f"{path}: {exc}") from exc
    for key, typ in _REQUIRED.items():
        if not isinstance(data.get(key), typ) or isinstance(data.get(key), bool):
            raise TaskError(f"{path}: `{key}` must be a {typ.__name__}")
    if data["template"] not in TEMPLATES:
        raise TaskError(f"{path}: template {data['template']!r} is not one of {', '.join(TEMPLATES)}")
    if data["timeout_s"] <= 0 or data["max_turns"] <= 0:
        raise TaskError(f"{path}: timeout_s and max_turns must be positive")
    fails = data.get("bad_solution_fails", [])
    if not isinstance(fails, list) or any(p not in PARTS for p in fails):
        raise TaskError(f"{path}: bad_solution_fails must list parts from {', '.join(PARTS)}")
    requires = data.get("requires", [])
    if not isinstance(requires, list) or not all(isinstance(m, str) and m for m in requires):
        raise TaskError(f"{path}: requires must list module names")
    builtin = data.get("builtin", [])
    if not isinstance(builtin, list) or not all(isinstance(e, str) and e for e in builtin):
        raise TaskError(f"{path}: builtin must list strings")
    probes = data.get("probe", [])
    if not isinstance(probes, list) or not all(
        isinstance(p, dict) and {"path", "body"} <= set(p) <= {"path", "body", "reply"}
        and all(isinstance(v, str) for v in p.values()) for p in probes
    ):
        raise TaskError(f"{path}: each [[probe]] needs path and body strings, with an optional reply string")
    task = Task(
        id=task_dir.name,
        dir=task_dir,
        title=str(data.get("title", task_dir.name)),
        prompt=data["prompt"].strip(),
        template=data["template"],
        timeout_s=data["timeout_s"],
        max_turns=data["max_turns"],
        bad_solution_fails=tuple(fails),
        requires=tuple(requires),
        builtin=tuple(builtin),
        probes=tuple(probes),
    )
    if not task.check_py.is_file():
        raise TaskError(f"{task_dir}: check.py is missing")
    if not task.solution_dir.is_dir():
        raise TaskError(f"{task_dir}: solution/ is missing")
    if task.bad_solution_dir.is_dir() != bool(task.bad_solution_fails):
        raise TaskError(f"{task_dir}: bad_solution/ and bad_solution_fails go together")
    return task


def all_task_dirs() -> list[Path]:
    return sorted(p for p in TASKS_DIR.iterdir() if p.is_dir() and (p / "task.toml").is_file())


def load_tasks(selector: str = "all") -> list[Task]:
    """`all` or a comma-separated list of task ids (a unique prefix such as `t03` works too)."""
    dirs = all_task_dirs()
    if selector.strip() in ("", "all"):
        return [load_task(d) for d in dirs]
    out: list[Task] = []
    for want in (s.strip() for s in selector.split(",") if s.strip()):
        found = [d for d in dirs if d.name == want] or [d for d in dirs if d.name.startswith(want)]
        if len(found) != 1:
            names = ", ".join(d.name for d in dirs)
            raise TaskError(f"task {want!r} matches {len(found)} tasks; known: {names}")
        out.append(load_task(found[0]))
    return out


# -- processes -------------------------------------------------------------------------------------------------
def epigram_exe() -> str:
    """The `epigram` next to this interpreter (the repo's .venv), else the one on PATH."""
    local = Path(sys.executable).parent / "epigram"
    if local.is_file():
        return str(local)
    found = shutil.which("epigram")
    if found is None:
        raise RuntimeError("epigram is not installed in this Python or on PATH")
    return found


def clean_env(path_prefix: Iterable[Path | str] = (), extra: dict[str, str] | None = None) -> dict[str, str]:
    """This process's environment without EPIGRAM__ overrides, with `path_prefix` and epigram's bin dir on PATH."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("EPIGRAM__") and k != "EPIGRAM_BENCH_PROJECT"}
    parts = [str(p) for p in path_prefix] + [str(Path(epigram_exe()).parent), env.get("PATH", "")]
    env["PATH"] = os.pathsep.join(p for p in parts if p)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return env


def run_cmd(
    cmd: Sequence[str], *, cwd: Path, env: dict[str, str], timeout: float, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd), cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
    )


# -- trial context and agents ----------------------------------------------------------------------------------
@dataclass(slots=True)
class TrialContext:
    trial_dir: Path
    bin_dir: Path
    hook_log: Path
    kit: bool
    env: dict[str, str]
    timeout_s: float
    max_turns: int


@dataclass(slots=True)
class AgentResult:
    exit_code: int | None
    turns: int | None
    cost_usd: float | None
    wall_s: float
    timed_out: bool = False
    error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class Agent(Protocol):
    name: str

    def run(self, task: Task, project: Path, ctx: TrialContext) -> AgentResult: ...


# -- project setup -----------------------------------------------------------------------------------------------
def copy_overlay_file(f: Path, src: Path, dest: Path) -> Path:
    """Copy `f` (a file under `src`) to the same relative path under `dest`."""
    target = dest / f.relative_to(src)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(f, target)
    return target


def copy_overlay(src: Path, dest: Path) -> list[Path]:
    """Copy every file under `src` to the same relative path under `dest`. Returns the written paths."""
    files = sorted(p for p in src.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    return [copy_overlay_file(f, src, dest) for f in files]


def create_project(task: Task, workdir: Path, *, kit: bool, env: dict[str, str]) -> Path:
    project = workdir / PROJECT_NAME
    proc = run_cmd(
        [epigram_exe(), "new", str(project), "--template", task.template, "--agent", "claude" if kit else "none"],
        cwd=workdir, env=env, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"epigram new failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    if task.setup_dir.is_dir():
        copy_overlay(task.setup_dir, project)
    return project


SHIM_TEMPLATE = """#!{python}
# epigram shim for one agent benchmark trial (bench/agent/epigram_shim.py). Generated; do not edit.
import sys
sys.path.insert(0, {bench_dir!r})
from epigram_shim import main
sys.exit(main(sys.argv[1:], log_path={log!r}))
"""


def write_shim(bin_dir: Path, hook_log: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "epigram"
    shim.write_text(SHIM_TEMPLATE.format(python=sys.executable, bench_dir=str(BENCH_DIR), log=str(hook_log)))
    shim.chmod(0o755)
    return shim


# -- scoring -------------------------------------------------------------------------------------------------------
def read_hook_log(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append({"error": f"unreadable hook log line: {line[:200]}"})
    return out


def _diag_key(d: dict[str, Any]) -> tuple[Any, ...]:
    return (d.get("code"), d.get("file"), d.get("line"), d.get("message"))


def _dedupe(diags: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    out = []
    for d in diags:
        if _diag_key(d) not in seen:
            seen.add(_diag_key(d))
            out.append(d)
    return out


def run_final_check(project: Path, env: dict[str, str]) -> dict[str, Any]:
    """`epigram --json check --full` in the project. Returns the envelope, or a synthetic failed one."""
    try:
        proc = run_cmd([epigram_exe(), "--json", "check", "--full"], cwd=project, env=env, timeout=CHECK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"ok": False, "diagnostics": [], "error": f"epigram check --full timed out after {CHECK_TIMEOUT_S} s"}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "diagnostics": [], "error": f"no JSON from epigram check (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[-2000:]}"}
    data["exit_code"] = proc.returncode
    return data


def run_behaviour(task: Task, project: Path, env: dict[str, str]) -> tuple[bool, str]:
    """Run the task's check.py with pytest. The project path reaches the fixtures as EPIGRAM_BENCH_PROJECT."""
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-header", "-rfE", str(task.check_py)]
    try:
        proc = run_cmd(cmd, cwd=project, env={**env, "EPIGRAM_BENCH_PROJECT": str(project)}, timeout=CHECK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, f"check.py timed out after {CHECK_TIMEOUT_S} s"
    output = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, output


def score(
    task: Task, project: Path, *, hook_log: Path, env: dict[str, str], before: dict[str, str] | None = None
) -> dict[str, Any]:
    # First, so that nothing the checks write into the project is measured.
    measured = measure.measure(task, project, before or {}, env)
    final = run_final_check(project, env)
    diags = [d for d in final.get("diagnostics", []) if isinstance(d, dict)]
    errors = [d for d in diags if d.get("severity") == "error"]
    seen_during = [
        d for rec in read_hook_log(hook_log) for d in rec.get("diagnostics", []) if isinstance(d, dict)
    ]
    invented = _dedupe(d for d in [*seen_during, *diags] if d.get("code") in INVENTED_API_CODES)
    rule_breaks = [d for d in errors if str(d.get("code", "")).startswith("F5")]
    behaviour_ok, behaviour_out = run_behaviour(task, project, env)
    parts = {
        "check": bool(final.get("ok")) and not errors and "error" not in final,
        "behaviour": behaviour_ok,
        "no_invented_api": not invented,
        "no_rule_breaks": not rule_breaks,
    }
    return {
        "parts": parts,
        "passed": all(parts.values()),
        "measurements": measured,
        "details": {
            "check_errors": errors,
            "check_error": final.get("error"),
            "invented_api": invented,
            "rule_breaks": rule_breaks,
            "hook_calls": len(read_hook_log(hook_log)),
            "behaviour_output": behaviour_out[-4000:],
        },
    }


# -- trials ----------------------------------------------------------------------------------------------------------
def run_trial(
    task: Task,
    agent: Agent,
    *,
    kit: bool,
    trial: int,
    out_dir: Path,
    timeout_scale: float = 1.0,
    keep_project: bool = False,
) -> dict[str, Any]:
    """Run one trial and write `<out_dir>/trials/<task>-<n>.json`. Returns the result dict."""
    trial_dir = out_dir / "trials" / f"{task.id}-{trial}"
    trial_dir.mkdir(parents=True, exist_ok=True)
    hook_log = trial_dir / "hook.jsonl"
    hook_log.unlink(missing_ok=True)
    bin_dir = trial_dir / "bin"
    write_shim(bin_dir, hook_log)
    env = clean_env([bin_dir])
    # Projects live outside this repository so the agent never sees the repo's own AGENTS.md or CLAUDE.md.
    workdir = Path(tempfile.mkdtemp(prefix=f"epigram-bench-{task.id}-"))
    result: dict[str, Any] = {
        "schema": SUMMARY_SCHEMA, "task": task.id, "trial": trial, "agent": agent.name, "kit": "on" if kit else "off",
    }
    start = time.perf_counter()
    try:
        project = create_project(task, workdir, kit=kit, env=env)
        before = measure.snapshot(project)
        ctx = TrialContext(trial_dir, bin_dir, hook_log, kit, env, task.timeout_s * timeout_scale, task.max_turns)
        agent_res = agent.run(task, project, ctx)
        (trial_dir / "agent.json").write_text(json.dumps(dataclasses.asdict(agent_res), indent=2, default=str))
        scored = score(task, project, hook_log=hook_log, env=clean_env(), before=before)
        result.update(scored)
        result.update({
            "turns": agent_res.turns,
            "cost_usd": agent_res.cost_usd,
            "agent_wall_s": round(agent_res.wall_s, 3),
            "agent_exit": agent_res.exit_code,
            "timed_out": agent_res.timed_out,
            "error": agent_res.error,
        })
        if keep_project:
            result["project"] = str(project)
    except Exception as exc:  # noqa: BLE001 - a broken trial is a failed trial, never a crashed suite
        result.update({
            "parts": dict.fromkeys(PARTS, False), "passed": False, "turns": None, "cost_usd": None,
            "agent_wall_s": None, "agent_exit": None, "timed_out": False, "error": f"{type(exc).__name__}: {exc}",
        })
    finally:
        if not keep_project:
            shutil.rmtree(workdir, ignore_errors=True)
    result["wall_s"] = round(time.perf_counter() - start, 3)
    (out_dir / "trials" / f"{task.id}-{trial}.json").write_text(json.dumps(result, indent=2, default=str))
    return result


def _mean(values: Iterable[float | int | None]) -> float | None:
    got = [float(v) for v in values if v is not None]
    return round(statistics.fmean(got), 3) if got else None


def _ci95(passed: int, n: int) -> list[float] | None:
    """95% Wilson score interval of a pass rate."""
    if not n:
        return None
    z, p = 1.96, passed / n
    mid = p + z * z / (2 * n)
    half = z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5
    scale = 1 + z * z / n
    return [round(max(0.0, (mid - half) / scale), 3), round(min(1.0, (mid + half) / scale), 3)]


def _measured(results: Sequence[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Per measurement, how many trials it applied to (`of`) and how many of those were true (`ok`)."""
    out = {}
    for name in measure.MEASUREMENTS:
        got = [v for r in results if (v := r.get("measurements", {}).get(name)) is not None]
        if got:
            out[name] = {"ok": sum(1 for v in got if v), "of": len(got)}
    return out


def summarize(results: Sequence[dict[str, Any]], *, agent: str, kit: str, meta: dict[str, Any] | None = None):
    by_task: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        by_task.setdefault(r["task"], []).append(r)
    tasks = {}
    for task_id in sorted(by_task):
        rs = by_task[task_id]
        costs = [r.get("cost_usd") for r in rs if r.get("cost_usd") is not None]
        tasks[task_id] = {
            "trials": len(rs),
            "passed": sum(1 for r in rs if r.get("passed")),
            "pass_rate": round(sum(1 for r in rs if r.get("passed")) / len(rs), 3),
            "parts": {p: round(sum(1 for r in rs if r.get("parts", {}).get(p)) / len(rs), 3) for p in PARTS},
            "mean_turns": _mean(r.get("turns") for r in rs),
            "mean_wall_s": _mean(r.get("wall_s") for r in rs),
            "cost_usd": round(sum(costs), 4) if costs else None,
            "ci95": _ci95(sum(1 for r in rs if r.get("passed")), len(rs)),
            "measurements": _measured(rs),
        }
    n = len(results)
    all_costs = [r.get("cost_usd") for r in results if r.get("cost_usd") is not None]
    overall = {
        "trials": n,
        "passed": sum(1 for r in results if r.get("passed")),
        "pass_rate": round(sum(1 for r in results if r.get("passed")) / n, 3) if n else 0.0,
        "parts": {p: round(sum(1 for r in results if r.get("parts", {}).get(p)) / n, 3) if n else 0.0 for p in PARTS},
        "mean_turns": _mean(r.get("turns") for r in results),
        "mean_wall_s": _mean(r.get("wall_s") for r in results),
        "cost_usd": round(sum(all_costs), 4) if all_costs else None,
        "ci95": _ci95(sum(1 for r in results if r.get("passed")), n),
        "measurements": _measured(results),
    }
    return {"schema": SUMMARY_SCHEMA, "agent": agent, "kit": kit, **(meta or {}), "tasks": tasks, "overall": overall}


def _fmt(value: Any, spec: str = "") -> str:
    if value is None:
        return "-"
    return format(value, spec)


def summary_markdown(summary: dict[str, Any]) -> str:
    """The summary as one Markdown table: pass rate per task, mean turns, wall time, cost."""
    lines = [
        f"# Agent benchmark: agent {summary['agent']}, kit {summary['kit']}",
        "",
        ("| Task | Trials | Pass rate | check | behaviour | no invented API | no rule breaks | Mean turns "
         "| Mean wall (s) | Cost (USD) |"),
        "|---|---|---|---|---|---|---|---|---|---|",
    ]

    def row(name: str, s: dict[str, Any]) -> str:
        parts = " | ".join(f"{s['parts'][p]:.0%}" for p in PARTS)
        return (f"| {name} | {s['trials']} | {s['pass_rate']:.0%} | {parts} | {_fmt(s['mean_turns'], '.1f')} "
                f"| {_fmt(s['mean_wall_s'], '.1f')} | {_fmt(s['cost_usd'], '.4f')} |")

    for task_id, s in summary["tasks"].items():
        lines.append(row(task_id, s))
    lines.append(row("**all**", summary["overall"]))
    overall = summary["overall"]
    if overall.get("ci95"):
        low, high = overall["ci95"]
        lines += ["", f"First-attempt pass rate {overall['pass_rate']:.0%}, 95% interval {low:.0%} to {high:.0%}."]
    if overall.get("measurements"):
        names = measure.MEASUREMENTS
        lines += ["", "Measurements (trials true / trials measured; they do not change pass or fail):", "",
                  "| Task | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
        for name, s in [*summary["tasks"].items(), ("**all**", overall)]:
            got = s.get("measurements", {})
            cells = [f"{got[m]['ok']}/{got[m]['of']}" if m in got else "-" for m in names]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def default_out_dir() -> Path:
    return DEFAULT_RESULTS / dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def run_suite(
    tasks: Sequence[Task],
    agent: Agent,
    *,
    kit: bool,
    trials: int,
    out_dir: Path,
    timeout_scale: float = 1.0,
    jobs: int = 1,
    keep_projects: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run every (task, trial) pair, write summary.json and summary.md in `out_dir`, return the summary."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pairs = [(t, n) for t in tasks for n in range(1, trials + 1)]

    def one(pair: tuple[Task, int]) -> dict[str, Any]:
        res = run_trial(pair[0], agent, kit=kit, trial=pair[1], out_dir=out_dir, timeout_scale=timeout_scale,
                        keep_project=keep_projects)
        if progress is not None:
            progress(res)
        return res

    if jobs <= 1:
        results = [one(p) for p in pairs]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(one, pairs))
    meta = {"created": dt.datetime.now().isoformat(timespec="seconds"), "trials_per_task": trials,
            "timeout_scale": timeout_scale}
    summary = summarize(results, agent=agent.name, kit="on" if kit else "off", meta=meta)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    (out_dir / "summary.md").write_text(summary_markdown(summary))
    return summary
