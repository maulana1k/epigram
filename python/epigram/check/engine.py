"""`epigram check` engine: runs the stages in order over one ProjectIndex.

| Stage | Default | --full | Codes |
|---|---|---|---|
| config | yes | yes | F1xx |
| discovery | yes | yes | F2xx, F3xx |
| api | yes | yes | F4xx |
| rules | yes | yes | F5xx |
| policy | yes | yes | F7xx, F8xx |
| models | no | yes | F209 |
| evals | no | yes | F210, F213, F605 |
| types | no | yes | F602, F603 |
| tests | no | yes | F601 |

``PATHS`` limit the AST stages (api, rules) to those files; config and discovery always run on the whole project.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from epigram.check import stages
from epigram.check.evals_stage import evals_stage
from epigram.check.index import ProjectIndex, build_index
from epigram.check.models_stage import models_stage
from epigram.diagnostics import Diagnostic

StageFn = Callable[[ProjectIndex], list[Diagnostic]]


@dataclass(frozen=True, slots=True)
class Stage:
    name: str
    fn: StageFn
    default: bool  # runs without --full
    scoped: bool  # PATHS limit which files it reports on


STAGES: tuple[Stage, ...] = (
    Stage("config", stages.config_stage, True, False),
    Stage("discovery", stages.discovery_stage, True, False),
    Stage("api", stages.api_stage, True, True),
    Stage("rules", stages.rules_stage, True, True),
    Stage("policy", stages.policy_stage, True, False),
    Stage("models", models_stage, False, False),
    Stage("evals", evals_stage, False, False),
    Stage("types", stages.types_stage, False, False),
    Stage("tests", stages.tests_stage, False, False),
)


@dataclass(slots=True)
class StageResult:
    name: str
    status: str  # ok | failed | skipped
    duration_ms: float

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "duration_ms": round(self.duration_ms, 1)}


@dataclass(slots=True)
class CheckResult:
    stages: list[StageResult]
    diagnostics: list[Diagnostic]
    index: ProjectIndex

    @property
    def counts(self) -> dict[str, int]:
        out = {"error": 0, "warning": 0, "info": 0}
        for d in self.diagnostics:
            out[d.severity] += 1
        return out

    @property
    def ok(self) -> bool:
        return self.counts["error"] == 0

    def data(self) -> dict[str, Any]:
        return {"stages": [s.to_json() for s in self.stages], "counts": self.counts}


# Codes that [check] cannot turn off or change: the record of each change, and a failing test.
FIXED_CODES = ("F601", "F802")


def apply_check_config(index: ProjectIndex, diags: list[Diagnostic]) -> list[Diagnostic]:
    """Apply `[check] disable` and `[check] severity` from epigram.toml. ``FIXED_CODES`` are never
    disabled or changed."""
    cfg = getattr(index.config, "check", None)
    if cfg is None:
        return diags
    disabled = set(cfg.disable)
    out = []
    for d in diags:
        if d.code in FIXED_CODES:
            out.append(d)
        elif d.code in disabled:
            continue
        elif d.code in cfg.severity and cfg.severity[d.code] != d.severity:
            out.append(dataclasses.replace(d, severity=cfg.severity[d.code]))
        else:
            out.append(d)
    return out


def _dedupe(diags: Iterable[Diagnostic]) -> list[Diagnostic]:
    seen: set[tuple[Any, ...]] = set()
    out = []
    for d in diags:
        key = (d.code, d.file, d.line) if d.code == "F201" else (d.code, d.file, d.line, d.message)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _drop_repeated_f406(per_stage: list[tuple[StageResult, list[Diagnostic]]]) -> None:
    """Discovery stops at the first guard misuse and the api stage reports them all from the source: drop the
    discovery copy of one the api stage also reports (same file, same problem)."""
    api = [d for r, found in per_stage if r.name == "api" for d in found if d.code == "F406"]
    for result, found in per_stage:
        if result.name == "discovery":
            found[:] = [d for d in found if not (
                d.code == "F406" and any(a.file == d.file and d.message.endswith(a.message) for a in api)
            )]


def run_check(
    root: Path,
    *,
    paths: Iterable[Path] | None = None,
    full: bool = False,
    profile: str | None = None,
) -> CheckResult:
    """Run the default stages (all stages with ``full``) and return every diagnostic found."""
    index = build_index(root, paths)
    index.profile = profile
    results: list[StageResult] = []
    per_stage: list[tuple[StageResult, list[Diagnostic]]] = []
    for stage in STAGES:
        if not (stage.default or full):
            results.append(StageResult(stage.name, "skipped", 0.0))
            continue
        start = time.perf_counter()
        status = "ok"
        try:
            found = stage.fn(index)
        except stages.Skipped as skip:
            found, status = skip.diagnostics, "skipped"
        if stage.scoped and index.scope is not None:
            found = [d for d in found if index.in_scope(d.file)]
        result = StageResult(stage.name, status, (time.perf_counter() - start) * 1000)
        results.append(result)
        per_stage.append((result, found))
    _drop_repeated_f406(per_stage)
    all_diags: list[Diagnostic] = []
    for result, found in per_stage:
        found = _dedupe(apply_check_config(index, found))
        if result.status == "ok" and any(d.severity == "error" for d in found):
            result.status = "failed"
        all_diags.extend(found)
    return CheckResult(results, _dedupe(all_diags), index)
