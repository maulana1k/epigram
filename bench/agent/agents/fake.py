"""A deterministic scripted agent: applies a task's known-good `solution/` (or `bad_solution/`) and costs nothing.

It behaves like a coding agent that writes one file per turn. With the kit on it runs the hooks the Claude kit would
run, through the trial's `epigram` shim: `epigram check --hook post` after every file (with a PostToolUse payload on
stdin) and `epigram check --hook stop` at the end. That exercises the hook log and the scorer end to end.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from harness import AgentResult, Task, TrialContext, copy_overlay_file, run_cmd

VARIANTS = ("good", "bad", "noop")


class FakeAgent:
    """`good` applies solution/, `bad` applies bad_solution/, `noop` changes nothing (the untouched project must
    fail its task, which shows the check is not vacuous)."""

    def __init__(self, variant: str = "good"):
        if variant not in VARIANTS:
            raise ValueError(f"unknown fake variant {variant!r}; choose one of {', '.join(VARIANTS)}")
        self.variant = variant
        self.name = "fake" if variant == "good" else f"fake-{variant}"

    def _hook(self, ctx: TrialContext, project: Path, kind: str, payload: dict) -> int:
        proc = run_cmd(
            [str(ctx.bin_dir / "epigram"), "check", "--hook", kind], cwd=project, env=ctx.env,
            timeout=max(ctx.timeout_s, 60), stdin=json.dumps(payload),
        )
        return proc.returncode

    def run(self, task: Task, project: Path, ctx: TrialContext) -> AgentResult:
        start = time.perf_counter()
        src = {"good": task.solution_dir, "bad": task.bad_solution_dir, "noop": None}[self.variant]
        if src is None:
            return AgentResult(exit_code=0, turns=0, cost_usd=0.0, wall_s=0.0, raw={"variant": "noop"})
        if not src.is_dir():
            return AgentResult(exit_code=1, turns=0, cost_usd=0.0, wall_s=0.0, error=f"{task.id} has no {src.name}/")
        written: list[Path] = []
        hook_exits = []
        for f in sorted(p for p in src.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            path = copy_overlay_file(f, src, project)
            written.append(path)
            if ctx.kit:  # PostToolUse after each write, like the Claude kit's hook
                hook_exits.append(self._hook(ctx, project, "post", {
                    "hook_event_name": "PostToolUse", "tool_name": "Write", "cwd": str(project),
                    "tool_input": {"file_path": str(path)},
                }))
        if ctx.kit:
            hook_exits.append(self._hook(ctx, project, "stop", {
                "hook_event_name": "Stop", "cwd": str(project), "stop_hook_active": False,
            }))
        return AgentResult(
            exit_code=0, turns=len(written), cost_usd=0.0, wall_s=time.perf_counter() - start,
            raw={"variant": self.variant, "files": [str(p.relative_to(project)) for p in written],
                 "hook_exits": hook_exits},
        )
