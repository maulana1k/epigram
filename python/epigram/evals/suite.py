"""Eval suite files (decision R4): `evals/<suite>.toml`, cases inline or in a JSON-lines file.

```toml
prompt = "support"                 # or: route = "/chat/support"
model = "fast"
judge_model = ""                   # needed by llm_judge
similarity_model = ""              # needed by similarity
min_score = 0.0

[[cases]]
vars = { question = "How long is the refund window?" }
expect = [{ scorer = "contains", value = "30 days" }, { scorer = "regex", value = "(?i)refund" }]
```

`parse_suite` checks the file alone (syntax, keys, scorers and their values); `check_references` checks what it names
against the project (prompt, route, models). Every problem is a `SuiteError` carrying an F213 diagnostic.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from epigram.diagnostics import Diagnostic
from epigram.errors import EpigramError

SUITE_DIR = "evals"
SUITE_NAME = re.compile(r"^[a-z0-9_-]{1,64}$")
SUITE_KEYS = frozenset({"prompt", "route", "model", "judge_model", "similarity_model", "min_score", "cases"})
CASE_KEYS = frozenset({"vars", "input", "expect"})
EXPECT_KEYS = frozenset({"scorer", "value", "weight", "label"})
BUILTIN_MOCK = "mock"  # `--model mock` without a `[models.mock]` entry: the scripted mock model (free)
ROUTE_KINDS = ("chat", "generate")


class SuiteError(EpigramError):
    """A problem in an eval suite (F213)."""

    def __init__(self, message: str, file: Path | str | None = None, line: int | None = None):
        super().__init__(message)
        self.diagnostic = Diagnostic.of("F213", message, file=str(file) if file is not None else None, line=line)


@dataclass(frozen=True, slots=True)
class Expect:
    scorer: str
    value: Any
    weight: float = 1.0
    label: str | None = None

    @property
    def check(self) -> str:
        """The name the per-check breakdown uses: the label, else the scorer."""
        return self.label or self.scorer


@dataclass(frozen=True, slots=True)
class Case:
    index: int
    expect: tuple[Expect, ...]
    vars: Mapping[str, str | int | float] | None = None
    input: str | None = None


@dataclass(frozen=True, slots=True)
class Suite:
    name: str
    path: Path
    cases: tuple[Case, ...]
    prompt: str | None = None
    route: str | None = None
    model: str | None = None
    judge_model: str | None = None
    similarity_model: str | None = None
    min_score: float | None = None

    @property
    def target(self) -> dict[str, str]:
        return {"prompt": self.prompt} if self.prompt is not None else {"route": self.route or ""}

    def scorers(self) -> set[str]:
        return {e.scorer for c in self.cases for e in c.expect}


def suite_path(root: Path, name: str) -> Path:
    if not SUITE_NAME.match(name):
        raise SuiteError(f"suite name must match [a-z0-9_-]{{1,64}} (the file evals/<suite>.toml); got {name!r}")
    return root / SUITE_DIR / f"{name}.toml"


def discover_suites(root: Path) -> list[str]:
    d = root / SUITE_DIR
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.toml") if SUITE_NAME.match(p.stem))


def _opt_str(data: Mapping[str, Any], key: str, file: Path) -> str | None:
    v = data.get(key)
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise SuiteError(f"{key} must be a string", file)
    return v


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _expect(raw: Any, where: str, file: Path) -> Expect:
    from epigram.evals.scorers import SCORERS

    if not isinstance(raw, Mapping):
        raise SuiteError(f"{where}: each expect entry must be a table with scorer and value", file)
    unknown = set(raw) - EXPECT_KEYS
    if unknown:
        raise SuiteError(f"{where}: unknown key(s) {', '.join(sorted(unknown))} (allowed: scorer, value, weight, label)",
                         file)
    name = raw.get("scorer")
    if name not in SCORERS:
        raise SuiteError(f"{where}: unknown scorer {name!r} (scorers: {', '.join(SCORERS)})", file)
    if "value" not in raw:
        raise SuiteError(f"{where}: scorer {name!r} needs a value", file)
    problem = SCORERS[name].check(raw["value"])
    if problem:
        raise SuiteError(f"{where}: scorer {name!r}: {problem}", file)
    weight = raw.get("weight", 1.0)
    if not _number(weight) or weight <= 0:
        raise SuiteError(f"{where}: weight must be a number above 0", file)
    label = raw.get("label")
    if label is not None and (not isinstance(label, str) or not label.strip() or len(label) > 64):
        raise SuiteError(f"{where}: label must be a non-empty string of at most 64 characters", file)
    return Expect(name, raw["value"], float(weight), label)


def _case(raw: Any, index: int, is_route: bool, file: Path, line: int | None = None) -> Case:
    where = f"case {index + 1}"
    if not isinstance(raw, Mapping):
        raise SuiteError(f"{where}: a case must be a table", file, line)
    unknown = set(raw) - CASE_KEYS
    if unknown:
        raise SuiteError(f"{where}: unknown key(s) {', '.join(sorted(unknown))} (allowed: vars, input, expect)",
                         file, line)
    expect = raw.get("expect")
    if not isinstance(expect, list) or not expect:
        raise SuiteError(f"{where}: expect must be a non-empty list", file, line)
    checks = tuple(_expect(e, where, file) for e in expect)
    if is_route:
        if "vars" in raw:
            raise SuiteError(f"{where}: a route suite takes input, not vars", file, line)
        text = raw.get("input")
        if not isinstance(text, str) or not text:
            raise SuiteError(f"{where}: a route suite needs input (the user text sent to the route)", file, line)
        return Case(index, checks, input=text)
    if "input" in raw:
        raise SuiteError(f"{where}: a prompt suite takes vars, not input", file, line)
    values = raw.get("vars", {})
    if not isinstance(values, Mapping) or not all(
        isinstance(k, str) and (isinstance(v, str) or _number(v)) for k, v in values.items()
    ):
        raise SuiteError(f"{where}: vars must be a table of strings or numbers", file, line)
    return Case(index, checks, vars=dict(values))


def _jsonl_cases(root: Path, rel: str, is_route: bool, file: Path) -> list[Case]:
    path = Path(os.path.realpath(root / rel))  # resolve() raises for a link to itself before Python 3.13
    base = (root / SUITE_DIR).resolve()
    if not rel.endswith(".jsonl") or base not in path.parents:
        raise SuiteError(f"cases must be inline [[cases]] or a .jsonl file under evals/; got {rel!r}", file)
    if not path.is_file():
        raise SuiteError(f"cases file {rel} not found", file)
    out: list[Case] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        raise SuiteError(f"cases file {rel} is not UTF-8 text", file) from None
    for n, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SuiteError(f"{rel} line {n}: not JSON ({exc.msg})", path, n) from None
        except (ValueError, RecursionError):  # a number too long, or lists nested too deeply
            raise SuiteError(f"{rel} line {n}: not JSON that can be read", path, n) from None
        out.append(_case(raw, len(out), is_route, path, n))
    return out


def parse_suite(root: Path, name: str) -> Suite:
    """Read and check `evals/<name>.toml` on its own. Raises `SuiteError` (F213)."""
    path = suite_path(root, name)
    rel = Path(SUITE_DIR) / path.name
    if not path.is_file():
        known = ", ".join(discover_suites(root)) or "none"
        raise SuiteError(f"no eval suite {name!r}: {rel} does not exist (suites: {known})", rel)
    try:
        text = path.read_text(encoding="utf-8")
    except ValueError as exc:
        raise SuiteError(f"{rel} does not parse: {exc}", rel) from None
    return parse_suite_text(root, name, text)


def parse_suite_text(root: Path, name: str, text: str) -> Suite:
    """`parse_suite` for the text of a suite file that need not exist yet. Also used by Studio."""
    rel = suite_path(root, name).relative_to(root)
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError) as exc:
        raise SuiteError(f"{rel} does not parse: {exc}", rel) from None
    unknown = set(data) - SUITE_KEYS
    if unknown:
        raise SuiteError(f"unknown key(s) {', '.join(sorted(unknown))} (allowed: {', '.join(sorted(SUITE_KEYS))})", rel)
    prompt, route = _opt_str(data, "prompt", rel), _opt_str(data, "route", rel)
    if (prompt is None) == (route is None):
        raise SuiteError("set exactly one target: prompt = \"<name>\" or route = \"/path\"", rel)
    if prompt is not None and "@" in prompt:
        raise SuiteError("prompt names the prompt only (\"support\"); pick versions with --prompt and --baseline", rel)
    min_score = data.get("min_score")
    if min_score is not None and (not _number(min_score) or not 0 <= min_score <= 1):
        raise SuiteError("min_score must be a number from 0 to 1", rel)
    raw_cases = data.get("cases")
    if isinstance(raw_cases, str):
        cases = _jsonl_cases(root, raw_cases, route is not None, rel)
    elif isinstance(raw_cases, list):
        cases = [_case(c, i, route is not None, rel) for i, c in enumerate(raw_cases)]
    else:
        raise SuiteError("cases must be [[cases]] tables or the path of a .jsonl file under evals/", rel)
    if not cases:
        raise SuiteError("the suite has no cases", rel)
    suite = Suite(
        name=name, path=rel, cases=tuple(cases), prompt=prompt, route=route, model=_opt_str(data, "model", rel),
        judge_model=_opt_str(data, "judge_model", rel), similarity_model=_opt_str(data, "similarity_model", rel),
        min_score=float(min_score) if min_score is not None else None,
    )
    used = suite.scorers()
    if "llm_judge" in used and suite.judge_model is None:
        raise SuiteError("scorer llm_judge needs judge_model", rel)
    if "similarity" in used and suite.similarity_model is None:
        raise SuiteError("scorer similarity needs similarity_model", rel)
    return suite


def _model_ok(config: Any, name: str, what: str, rel: Path, *, allow_mock: bool = False) -> None:
    from epigram.config import LLM_PROVIDERS

    if allow_mock and name == BUILTIN_MOCK and name not in config.models:
        return
    cfg = config.models.get(name)
    if cfg is None:
        known = ", ".join(sorted(config.models)) or "none"
        raise SuiteError(f"{what} {name!r} is not a model in epigram.toml (models: {known})", rel)
    if what != "similarity_model" and cfg.provider not in LLM_PROVIDERS and (
        cfg.provider not in config.providers or config.providers[cfg.provider].protocol == "http"
    ):
        raise SuiteError(f"{what} {name!r} is not a language model (provider {cfg.provider!r})", rel)


def check_references(
    suite: Suite, config: Any, prompts: Any = None, routes: Iterable[Any] = (), *, model: str | None = None
) -> str | None:
    """Check the prompt, route and models the suite names (`model` overrides the suite's). Returns the model the
    prompt target runs on (None for a route target). Raises `SuiteError` (F213)."""
    rel = suite.path
    if suite.judge_model is not None:
        _model_ok(config, suite.judge_model, "judge_model", rel)
    if suite.similarity_model is not None:
        _model_ok(config, suite.similarity_model, "similarity_model", rel)
    if suite.route is not None:
        specs = [r for r in routes if r.path == suite.route and r.method.upper() == "POST"]
        if not specs:
            known = ", ".join(sorted({r.path for r in routes if r.kind in ROUTE_KINDS})) or "none"
            raise SuiteError(f"route {suite.route!r} has no POST handler (chat and generate routes: {known})", rel)
        if specs[0].kind not in ROUTE_KINDS:
            raise SuiteError(f"route {suite.route!r} is a {specs[0].kind} route; evals run chat and generate routes",
                             rel)
        if model is not None and model != BUILTIN_MOCK:
            raise SuiteError("--model on a route suite: only --model mock (the route picks its own model)", rel)
        return None
    chosen = model or suite.model
    if chosen is None:
        raise SuiteError("a prompt suite needs model = \"<name>\" (or --model)", rel)
    _model_ok(config, chosen, "model", rel, allow_mock=True)
    if prompts is not None:
        from epigram.conventions.prompts import PromptNotFound

        try:
            prompts.get(suite.prompt)
        except PromptNotFound as exc:
            raise SuiteError(str(exc), rel) from None
    return chosen


def check_vars(suite: Suite, prompt: Any) -> None:
    """Every case's vars must be exactly the prompt version's variables (F213 before anything runs)."""
    declared = set(prompt.variables)
    for c in suite.cases:
        given = set(c.vars or {})
        if given != declared:
            missing, extra = sorted(declared - given), sorted(given - declared)
            parts = ([f"missing {', '.join(missing)}"] if missing else []) + (
                [f"undeclared {', '.join(extra)}"] if extra else [])
            raise SuiteError(f"case {c.index + 1}: vars do not match {prompt.ref} ({'; '.join(parts)})", suite.path)
