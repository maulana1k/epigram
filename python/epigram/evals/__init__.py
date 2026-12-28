"""`epigram eval`: eval suites, scorers and the runner. Internal API; the CLI is the surface."""

from __future__ import annotations

from epigram.evals.runner import EvalReport, SuiteResult, evaluate, run_suite, write_results
from epigram.evals.scorers import SCORERS, ScoreContext, Scorer
from epigram.evals.suite import Suite, SuiteError, check_references, discover_suites, parse_suite

__all__ = [
    "SCORERS",
    "EvalReport",
    "ScoreContext",
    "Scorer",
    "Suite",
    "SuiteError",
    "SuiteResult",
    "check_references",
    "discover_suites",
    "evaluate",
    "parse_suite",
    "run_suite",
    "write_results",
]
