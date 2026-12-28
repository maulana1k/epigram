"""Agent benchmark runner.

    python bench/agent/run.py --agent fake                     # free: scripted known-good solutions
    python bench/agent/run.py --agent claude --confirm-spend   # real Claude Code runs: costs usage

Options: --tasks all|<id,...>  --trials N  --kit on|off  --out DIR  --timeout-scale F  --jobs N  --keep-projects.
Writes `trials/<task>-<n>.json` per trial, `summary.json` and `summary.md` in --out
(default bench/results/agent/<timestamp>/, gitignored). Exit code 0 when every trial passed, 1 otherwise, 2 on usage.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness
from agents import AGENTS, get_agent


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bench/agent/run.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--agent", choices=AGENTS, default="fake", help="fake (free, default) or claude (costs usage)")
    p.add_argument("--tasks", default="all", help="all, or comma-separated task ids (default: all)")
    p.add_argument("--trials", type=int, default=1, help="trials per task (default: 1)")
    p.add_argument("--kit", choices=("on", "off"), default="on", help="with or without the Claude agent kit")
    p.add_argument("--out", type=Path, default=None, help="results directory (default: bench/results/agent/<ts>/)")
    p.add_argument("--timeout-scale", type=float, default=1.0, help="multiply every task's timeout_s (default: 1)")
    p.add_argument("--jobs", type=int, default=1, help="trials run at the same time (default: 1)")
    p.add_argument("--keep-projects", action="store_true", help="keep each trial's project directory")
    p.add_argument("--fake-variant", choices=("good", "bad", "noop"), default="good",
                   help="fake agent only: apply solution/ (good), bad_solution/ (bad) or nothing (noop)")
    p.add_argument("--model", default=None, help="claude only: model alias or name (default: the CLI default)")
    p.add_argument("--max-budget-usd", type=float, default=None, help="claude only: spend cap per trial")
    p.add_argument("--confirm-spend", action="store_true",
                   help="claude only: required, because every trial spends real usage")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.trials < 1 or args.jobs < 1 or args.timeout_scale <= 0:
        print("--trials and --jobs must be at least 1 and --timeout-scale above 0", file=sys.stderr)
        return 2
    try:
        tasks = harness.load_tasks(args.tasks)
    except harness.TaskError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.agent == "fake" and args.fake_variant == "bad":
        tasks = [t for t in tasks if t.bad_solution_fails]
    for t in [t for t in tasks if t.missing()]:
        print(f"skipping {t.id}: needs {', '.join(t.missing())} (for example pip install epigram[onnx])", file=sys.stderr)
    tasks = [t for t in tasks if not t.missing()]
    total = len(tasks) * args.trials
    if args.agent == "claude" and not args.confirm_spend:
        print(f"--agent claude runs {total} real Claude Code trial(s) (kit {args.kit}) and costs usage. "
              "Re-run with --confirm-spend to start (see docs/content/contributing/agent-benchmark.md).",
              file=sys.stderr)
        return 2
    agent = get_agent(args.agent, variant=args.fake_variant, model=args.model, max_budget_usd=args.max_budget_usd)
    # Absolute: hooks and the agent run with cwd = the trial project, so relative paths (hook log, settings) break.
    out_dir = (args.out or harness.default_out_dir()).resolve()
    print(f"agent {agent.name}, kit {args.kit}: {len(tasks)} task(s) x {args.trials} trial(s) -> {out_dir}",
          file=sys.stderr)

    def progress(res: dict) -> None:
        failed = [p for p in harness.PARTS if not res.get("parts", {}).get(p)]
        status = "pass" if res.get("passed") else "FAIL " + ",".join(failed)
        extra = f" ({res['error']})" if res.get("error") else ""
        print(f"  {res['task']} #{res['trial']}: {status} in {res['wall_s']:.1f} s{extra}", file=sys.stderr)

    summary = harness.run_suite(
        tasks, agent, kit=args.kit == "on", trials=args.trials, out_dir=out_dir, timeout_scale=args.timeout_scale,
        jobs=args.jobs, keep_projects=args.keep_projects, progress=progress,
    )
    print(harness.summary_markdown(summary))
    return 0 if summary["overall"]["passed"] == summary["overall"]["trials"] else 1


if __name__ == "__main__":
    sys.exit(main())
