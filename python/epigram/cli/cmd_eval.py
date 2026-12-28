"""`epigram eval <suite>`: run an eval suite and gate on a baseline.

    epigram eval <suite> [--model M] [--prompt name@vN] [--baseline name@vN | --baseline-file F] [--margin X]
                       [--repeats N] [--max-cost-usd X] [--json]

Exit 0 pass, 1 gate failed (F604) or run incomplete (F605), 2 usage or suite error (F213). Every run writes a results
file to `[eval] results_dir`. Starts the app in-process (models, prompts, routes) and stops it when done.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from epigram.cli._common import EXIT_USAGE, CliError, emit, load, root_of, wants_json
from epigram.diagnostics import visible


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("eval", parents=[common], help="run an eval suite and compare with a baseline")
    p.add_argument("suite", help="suite name: the file evals/<suite>.toml")
    p.add_argument("--model", default=None, help="model to run a prompt suite on (default: the suite's model); "
                   "mock: the scripted mock model (free)")
    p.add_argument("--prompt", default=None, metavar="NAME@vN", help="candidate prompt version (default: the highest)")
    base = p.add_mutually_exclusive_group()
    base.add_argument("--baseline", default=None, metavar="NAME@vN", help="baseline prompt version, run on the same cases")
    base.add_argument("--baseline-file", default=None, metavar="FILE", help="compare with a stored results file")
    p.add_argument("--margin", type=float, default=None, help="allowed drop below the baseline (default: [eval] margin)")
    p.add_argument("--repeats", type=int, default=1, help="runs per case (default: 1)")
    p.add_argument("--max-cost-usd", type=float, default=None,
                   help="stop the run at this spend (default: [eval] max_cost_usd)")
    p.set_defaults(func=run)


def _suite_error(args: argparse.Namespace, exc: Any) -> int:
    print("error: " + visible(str(exc), keep="\n\t"), file=sys.stderr)
    if wants_json(args):
        emit(args, command="eval", ok=False, data={"error": str(exc)}, diagnostics=[exc.diagnostic])
    return EXIT_USAGE


def _version_ref(prompts: Any, name: str, given: str | None, flag: str) -> str:
    from epigram.conventions.prompts import parse_ref

    if given is None:
        return prompts.get(name).ref
    parsed = parse_ref(given)
    if parsed is None:
        raise CliError(f"{flag}: expected <name>@v<N>, for example {name}@v2; got {given!r}", EXIT_USAGE)
    if parsed[0] != name:
        raise CliError(f"{flag}: the suite targets prompt {name!r}; got {given!r}", EXIT_USAGE)
    return given


def _redactor(app: Any) -> Any:
    mode = app.config.storage.log_prompts
    if mode == "full":
        return None
    if mode == "off":
        return lambda _text: None
    return app.pipeline._redactor({})


def resolve(app: Any, suite: Any, model: str | None, prompt: str | None, baseline: str | None) -> dict[str, Any]:
    """What `evaluate` runs: the model and the prompt versions, checked against the app. Raises SuiteError or
    CliError. Also used by Studio."""
    from epigram.evals.suite import check_references

    chosen = check_references(suite, app.config, app.prompts, app.routes, model=model)
    if suite.route is not None:
        if prompt or baseline:
            raise CliError("--prompt and --baseline pick prompt versions; this suite targets a route "
                           "(compare routes with --baseline-file)", EXIT_USAGE)
        return {"model": model, "prompt": None, "baseline": None}  # None, or the mock model
    return {"model": chosen, "prompt": _version_ref(app.prompts, suite.prompt, prompt, "--prompt"),
            "baseline": _version_ref(app.prompts, suite.prompt, baseline, "--baseline") if baseline else None}


async def run_on(app: Any, root: Path, suite: Any, picked: dict[str, Any], *, margin: float | None = None,
                 max_cost_usd: float | None = None, **options: Any) -> Any:
    """Run `suite` inside a started app, with `picked` from `resolve`, and write the results file. Also used by
    Studio."""
    from epigram.evals.runner import evaluate, write_results

    config = app.config.eval
    report = await evaluate(
        app, suite, **picked, margin=margin if margin is not None else config.margin,
        max_cost_usd=max_cost_usd if max_cost_usd is not None else config.max_cost_usd, redact=_redactor(app), **options)
    write_results(root, config.results_dir, report)
    return report


async def _run(args: argparse.Namespace, config: Any, root: Path) -> Any:
    from epigram.app import Epigram
    from epigram.evals.suite import parse_suite

    suite = parse_suite(root, args.suite)
    app = Epigram(root, config=config)

    async def no_dev_key() -> None:  # the dev profile creates and prints an admin key; an eval run needs none
        return None

    app._ensure_dev_key = no_dev_key  # type: ignore[method-assign]
    app.asgi()
    await app.startup()
    try:
        return await run_on(
            app, root, suite, resolve(app, suite, args.model, args.prompt, args.baseline),
            baseline_file=Path(args.baseline_file) if args.baseline_file else None, margin=args.margin,
            repeats=args.repeats, max_cost_usd=args.max_cost_usd)
    finally:
        await app.shutdown()


def _fmt(v: float | None, spec: str = ".3f") -> str:
    return "-" if v is None else format(v, spec)


def _side_line(label: str, s: dict[str, Any]) -> str:
    return (f"{label} {visible(str(s['ref']))}   score: {s['score']:.3f}   n: {s['n']} ({s['samples']} samples)   "
            f"stdev: {_fmt(s['stdev'])}   cost: {s['cost_usd']:.6f} USD")


def _human(data: dict[str, Any], report: Any) -> None:
    from epigram.cli._common import format_table

    target = ", ".join(f"{k} {v}" for k, v in data["target"].items())
    model = data["candidate"]["model"]
    print(visible(f"suite: {data['suite']} ({target}{f', model {model}' if model else ''})"))
    print(_side_line("candidate:", data["candidate"]))
    base = data["baseline"]
    if base is not None:
        print(_side_line("baseline: ", base))
        cmp = data["comparison"]
        noise = cmp["noise"]
        where = ("inside the noise: not a real difference at this sample size" if cmp["within_noise"]
                 else "outside the noise")
        band = f"noise: +/-{noise:.3f}" if noise is not None else "noise: unknown below 2 cases"
        print(f"difference: {cmp['difference']:+.3f}   ({band}; {where})")
        print(f"margin: {data['margin']:g}")
    rows = []
    base_checks = {(c["check"], c["scorer"]): c["mean"] for c in (base or {}).get("checks", [])}
    for c in data["candidate"]["checks"]:
        rows.append((c["check"], c["scorer"], f"{c['mean']:.3f}",
                     _fmt(base_checks.get((c["check"], c["scorer"])))))
    if rows:
        print(format_table(["CHECK", "SCORER", "CANDIDATE", "BASELINE"], rows))
    cases = f"{report.candidate.passed} of {len(report.candidate.cases)} cases passed"
    if report.result == "pass" and not report.has_bar:
        print(f"result: no bar set ({cases}; set min_score in the suite, or compare with --baseline)")
    else:
        print(f"result: {report.result} ({cases})")
    if data.get("results_file"):
        print(f"results: {visible(data['results_file'])}")


def run(args: argparse.Namespace) -> int:
    import asyncio

    from epigram.evals.suite import SuiteError

    if args.repeats < 1:
        raise CliError("--repeats must be 1 or more", EXIT_USAGE)
    if args.margin is not None and not 0 <= args.margin <= 1:
        raise CliError("--margin must be from 0 to 1", EXIT_USAGE)
    if args.max_cost_usd is not None and args.max_cost_usd < 0:
        raise CliError("--max-cost-usd must be 0 or more", EXIT_USAGE)
    config = load(args)
    root = root_of(args)
    try:
        report = asyncio.run(_run(args, config, root))
    except SuiteError as exc:
        return _suite_error(args, exc)
    data = report.to_json(outputs=False)
    diags = data.pop("diagnostics")
    del diags  # the envelope carries them as Diagnostic objects
    return emit(args, command="eval", ok=report.result == "pass", data=data, diagnostics=report.diagnostics,
                human=lambda: _human(data, report))
