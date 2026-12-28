"""The `evals` stage of `epigram check --full`.

It reads every suite in `evals/` and reports problems as F213: the file itself, and the prompt, route and models it
names. Nothing is called.

With `[check] eval = true` it also runs the valid suites, on the mock model only, to prove they run: a case that ends
in an error is F605. Scores are not judged (the mock answers the same text to every prompt, so no gate applies), and
`llm_judge` checks are left out (the mock cannot answer yes or no). The run happens in a child process (this module)
with a temporary data directory and hosted model calls blocked, so it costs nothing and writes nothing to the project.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from epigram.check.index import ProjectIndex
from epigram.diagnostics import Diagnostic

_MODEL_SCORER = "llm_judge"


def _relative(diag: Diagnostic, root: Path) -> Diagnostic:
    if diag.file and Path(diag.file).is_absolute():
        with contextlib.suppress(ValueError):
            return dataclasses.replace(diag, file=Path(diag.file).resolve().relative_to(root.resolve()).as_posix())
    return diag


def evals_stage(index: ProjectIndex) -> list[Diagnostic]:
    files = sorted((index.root / "evals").glob("*.toml"))
    if not files:
        return []
    from epigram.conventions.prompts import discover_prompts
    from epigram.errors import StartupError
    from epigram.evals.suite import BUILTIN_MOCK, SuiteError, check_references, check_vars, parse_suite

    out: list[Diagnostic] = []
    prompts = None
    try:
        prompts = discover_prompts(index.root)
    except StartupError as exc:
        if exc.diagnostic is not None:
            out.append(exc.diagnostic)
    config = index.config
    routes = index.extra.get("routes")  # set by the discovery stage when the routes import
    valid: list[str] = []
    for path in files:
        try:
            suite = parse_suite(index.root, path.stem)
            if config is None or (suite.route is not None and routes is None):
                continue
            # `model` only when the suite names none: it may be given with `epigram eval --model`
            model = BUILTIN_MOCK if suite.route is None and suite.model is None else None
            check_references(suite, config, prompts, routes or (), model=model)
            if suite.prompt is not None:
                if prompts is None:
                    continue
                check_vars(suite, prompts.get(suite.prompt))  # the default candidate: the highest version
            valid.append(suite.name)
        except SuiteError as exc:
            out.append(_relative(exc.diagnostic, index.root))
    if valid and config is not None and config.check.eval:
        out += _run_child(index, valid)
    return out


def _incomplete(message: str, file: str | None = None) -> Diagnostic:
    return Diagnostic.of("F605", message, file=file, hint="run `epigram eval <suite> --model mock` to see the errors")


def _run_child(index: ProjectIndex, names: list[str]) -> list[Diagnostic]:
    with tempfile.TemporaryDirectory(prefix="epigram-check-eval-") as tmp:
        report = Path(tmp) / "report.json"
        env = dict(os.environ)
        env["EPIGRAM__STORAGE__PATH"] = str(Path(tmp) / "data")
        cmd = [sys.executable, "-m", "epigram.check.evals_stage", str(index.root), index.profile or "", str(report),
               *names]
        res = subprocess.run(cmd, cwd=index.root, capture_output=True, text=True, check=False, env=env)
        try:
            found = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            tail = (res.stdout + res.stderr).strip().splitlines()[-1:] or [""]
            return [_incomplete(f"the eval suites could not run (exit code {res.returncode}): {tail[0][:200]}")]
    return [_incomplete(d["message"], d["file"]) for d in found]


# -- the child process -----------------------------------------------------------------------------------------
async def _run_suites(root: Path, profile: str | None, names: list[str]) -> list[dict[str, Any]]:
    from epigram.app import Epigram
    from epigram.config import load_config
    from epigram.evals.runner import run_suite
    from epigram.evals.suite import BUILTIN_MOCK, parse_suite
    from epigram.models._http import hosted_calls

    found: list[dict[str, Any]] = []
    with hosted_calls(False):  # a second guard besides the mock model: no request leaves for a hosted provider
        config = load_config(root, profile)
        app = Epigram(root, config=config)

        async def no_dev_key() -> None:  # as `epigram eval`: the run needs no admin key
            return None

        app._ensure_dev_key = no_dev_key  # type: ignore[method-assign]
        app.asgi()
        await app.startup()
        try:
            for name in names:
                suite = parse_suite(root, name)
                cases = [dataclasses.replace(c, expect=tuple(e for e in c.expect if e.scorer != _MODEL_SCORER))
                         for c in suite.cases]
                cases = [c for c in cases if c.expect]
                if not cases:
                    continue
                suite = dataclasses.replace(suite, cases=tuple(cases), judge_model=None)
                ref = app.prompts.get(suite.prompt).ref if suite.prompt is not None else None
                result = await run_suite(app, suite, model=BUILTIN_MOCK, prompt=ref,
                                         max_cost_usd=config.eval.max_cost_usd)
                if not result.complete:
                    found.append({
                        "file": suite.path.as_posix(),
                        "message": f"suite {name!r}: {result.errors} of {len(result.cases)} case(s) ended in an error "
                                   "on the mock model",
                    })
        finally:
            await app.shutdown()
    return found


def main(argv: list[str]) -> int:
    import asyncio

    root, profile, report, *names = argv
    found = asyncio.run(_run_suites(Path(root), profile or None, names))
    Path(report).write_text(json.dumps(found), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
