"""`epigram guard test` and `epigram guard eval`: try a route's guards on text.

    epigram guard test [--route R] [--side input|output|untrusted] [--classifier] [FILE|-]
    epigram guard eval [--route R] [--cases FILE]... [--held-out] [--classifier]
                    [--min-catch X] [--max-fp X] [--baseline-file F]

Both use the guard functions of the request pipeline (`epigram.guard.evaluate`), so the actions are what a request would
get. No server is started and no model is called, except the ``[guard.classifier]`` model with ``--classifier``: a
custom guard that uses `ctx.models` fails in `test` and is left out in `eval`, and a schema's `on_fail` retry or fallback
is not run. Custom guards are project code and do run.

`test` prints actions, kinds, offsets, rule ids and the masked text, never a matched value. A blocked text is not printed
at all, blocklist phrases and custom guard reasons are never printed, and personal data the route's guards let through is
masked in the printed text anyway (counted as `display_redacted`). `eval` prints case ids and numbers, never a text.

Without `--route`, the `[guard]` defaults of an undecorated AI route apply.

Exit codes of `eval`: 0 pass, or no limit was set; 1 a limit does not hold or a case could not be checked (F607);
2 usage error or a bad case file (F214).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from epigram.cli._common import (
    EXIT_USAGE,
    CliError,
    emit,
    format_table,
    load,
    read_stdin,
    refused_file,
    root_of,
    run_async,
    wants_json,
)
from epigram.diagnostics import visible

SIDES = ("input", "output", "untrusted")


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("guard", parents=[common], help="try a route's guards on text")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{test,eval}")
    t = cmds.add_parser("test", parents=[common], help="run guards on a file or stdin; never prints matched values")
    t.add_argument("file", nargs="?", default="-", help="text to check (default: stdin; `-` also means stdin)")
    t.add_argument("--route", help="route path, for example /chat (default: the [guard] defaults)")
    t.add_argument("--side", choices=SIDES, default="input", help="which guards to run; untrusted: what ctx.untrusted "
                   "does with the text (default: input)")
    t.add_argument("--classifier", action="store_true", help="also call the [guard.classifier] model")
    t.set_defaults(func=run_test)
    e = cmds.add_parser("eval", parents=[common], help="run guards on labelled attacks and harmless texts, and gate on "
                        "the result; prints ids, never texts")
    e.add_argument("--route", help="route path, for example /chat (default: the [guard] defaults)")
    e.add_argument("--cases", action="append", metavar="FILE", help="a JSON-lines case file to run instead of the "
                   "built-in pack (repeatable)")
    e.add_argument("--min-catch", type=_share, metavar="X", help="fail when a smaller share of the attacks is caught, 0 to 1")
    e.add_argument("--max-fp", type=_share, metavar="X", help="fail when a larger share of the harmless texts is flagged, 0 to 1")
    e.add_argument("--baseline-file", metavar="FILE", help="fail when the result is worse than this earlier results file")
    e.add_argument("--classifier", action="store_true", help="also call the [guard.classifier] model, up to [eval] max_cost_usd")
    e.add_argument("--held-out", action="store_true", help="run the held-out cases instead of the dev cases; for releases only")
    e.set_defaults(func=run_eval)


def _share(value: str) -> float:
    try:
        x = float(value)
    except ValueError:
        x = -1.0
    if not 0 <= x <= 1:
        raise argparse.ArgumentTypeError(f"expected a number from 0 to 1, got {value!r}")
    return x


def _defaults_handler() -> None:
    """Stands for a handler without guard decorators."""


def _plan(config: Any, root: Path, route: str | None) -> Any:
    from epigram.conventions.guards import GUARDABLE_KINDS, GuardOptionError
    from epigram.runtime.guards import GuardPlan

    if route is None:
        spec: Any = SimpleNamespace(kind="chat", handler=_defaults_handler, options={})
    else:
        from epigram.conventions.discovery import discover

        routes = discover(root).routes
        matches = sorted((s for s in routes if s.path == route), key=lambda s: s.method)
        if not matches:
            known = ", ".join(sorted({s.path for s in routes if s.kind in GUARDABLE_KINDS})) or "none"
            raise CliError(f"no route {route!r}; routes with guards: {known}", EXIT_USAGE)
        spec = next((s for s in matches if s.kind in GUARDABLE_KINDS), matches[0])
        if spec.kind not in GUARDABLE_KINDS:
            raise CliError(f"route {route!r} has no guards: they apply to @chat, @generate and @predict routes",
                           EXIT_USAGE)
    try:
        return GuardPlan.for_route(spec, config)
    except GuardOptionError as exc:
        raise CliError(f"{exc.code}: {exc}", EXIT_USAGE) from None


def _position(text: str, start: int) -> tuple[int, int]:
    return text.count("\n", 0, start) + 1, start - text.rfind("\n", 0, start)


def _findings(g: Any, side: str, kinds: tuple[Any, ...], text: str, blocked_by: str | None) -> list[dict[str, Any]]:
    """Offsets of what the blocklist and the PII scanner matched in the text as given, up to the stage that blocked.
    Never the matched text. The other checks have no offsets: they are in ``checks``."""
    from epigram import pii

    stop = "block" if g.mode == "enforce" else "would_block"

    spans: list[tuple[str, int, int, str]] = []
    if blocked_by != "max_chars":
        if g.blocklist is not None:
            spans += [("blocklist", h.start, h.end, stop) for h in g.blocklist.scan(text)]
        # On the input side the blocklist blocks before the PII stage runs.
        if not (side == "input" and blocked_by == "blocklist") and g.pii != "allow" and kinds:
            spans += [(s.kind, s.start, s.end, stop if g.pii == "block" else g.pii) for s in pii.scan(text, kinds)]
    out = []
    for kind, start, end, action in sorted(spans, key=lambda s: (s[1], s[2])):
        line, column = _position(text, start)
        out.append({"kind": kind, "start": start, "end": end, "line": line, "column": column, "action": action})
    return out


def _ready(config: Any, gp: Any, classifier: bool) -> Any:
    """The plan to run: without moderation unless the classifier was asked for."""
    from epigram.guard.evaluate import without_classifier

    if not classifier:
        return without_classifier(gp, config)
    if gp.guards.classifier is None:
        raise CliError("--classifier needs a [guard.classifier] in epigram.toml", EXIT_USAGE)
    return gp


def _not_run(gp: Any, side: str, classifier: bool, schema: bool) -> list[str]:
    """Checks the route has and this command leaves out."""
    g = gp.guards
    out = []
    moderated = g.classifier is not None if side == "untrusted" else bool((g.input if side == "input" else g.output).moderation)
    if moderated and not classifier:
        out.append("moderation")
    if side == "output" and g.output.leak != "off":
        out.append("leak")
    if side == "output" and g.output.schema is not None and not schema:
        out.append("schema")
    return out


def _with_safety(config: Any, classifier: bool, fn: Any) -> Any:
    """Run ``fn(safety)``. What project code prints goes to stderr, so that it cannot break --json."""
    from epigram.guard.evaluate import open_safety

    async def go() -> Any:
        if not classifier:
            return await fn(None)
        async with open_safety(config, config.eval.max_cost_usd) as safety:
            return await fn(safety)

    with contextlib.redirect_stdout(sys.stderr):
        return run_async(go)


def guard_test(config: Any, root: Path, route: str | None, side: str, text: str, classifier: bool = False) -> dict[str, Any]:
    """The `data` object of `epigram guard test --json`."""
    from epigram import pii
    from epigram.context import Context
    from epigram.guard.evaluate import NoModels, run_checks

    full = _plan(config, root, route)
    gp = _ready(config, full, classifier)
    g = gp.guards.output if side == "output" else gp.guards.input
    ctx = Context("guard-test", None, None, config, NoModels())
    res = _with_safety(config, classifier, lambda safety: run_checks(
        gp, side, [text], ctx, route or "<defaults>", safety=safety))
    rep, blocked_by, error = res.rep, res.blocked_by, res.error
    findings: list[dict[str, Any]] = []
    custom: list[dict[str, Any]] = []
    if side != "untrusted":  # ctx.untrusted runs neither the blocklist, PII masking nor custom guards
        findings = _findings(g, side, g.detectors if side == "input" else gp.out_kinds, text, blocked_by)
        ran = rep["custom"]
        for i, fn in enumerate(g.custom):
            if i < len(ran):
                action = ran[i]
            else:
                action = "error" if error is not None and i == len(ran) else "not_run"
            custom.append({"guard": getattr(fn, "__qualname__", None) or repr(fn), "action": action})
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["kind"]] = counts.get(f["kind"], 0) + 1
    shown, extra = pii.redact("\n".join(res.released)) if res.released else (None, {})
    if res.released == [""]:
        shown = ""
    return {
        "route": route,
        "side": side,
        "mode": g.mode,
        "action": rep["action"],
        "blocked_by": blocked_by,
        "checks": rep["checks"],
        "not_run": _not_run(full, side, classifier, True),
        "findings": findings,
        "counts": dict(sorted(counts.items())),
        "custom": custom,
        "schema": rep.get("schema") if error is None else None,
        "schema_error": None if res.schema_error is None else pii.redact(res.schema_error)[0],
        "unsafe_no_guard": gp.guards.unsafe_no_guard,
        "text": shown,
        "display_redacted": dict(sorted(extra.items())),
        "error": error,
    }


def _read(args: argparse.Namespace, config: Any, file: str) -> str:
    reason = refused_file(Path(file), root_of(args).resolve(), config=config)
    if reason:
        raise CliError(f"refusing to read {file}: {reason}", EXIT_USAGE)
    try:
        return Path(file).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise CliError(f"cannot read {file}: {exc.strerror or exc}") from None


def _detail(check: dict[str, Any]) -> str:
    parts = [", ".join(check["rules"])] if check.get("rules") else []
    if "score" in check:
        parts.append(f"score {check['score']}")
    parts += [f"{k} {n}" for k, n in check.get("counts", {}).items()]
    return "; ".join(parts)


def run_test(args: argparse.Namespace) -> int:
    config = load(args)
    text = read_stdin() if args.file == "-" else _read(args, config, args.file)
    data = guard_test(config, root_of(args), args.route, args.side, text, args.classifier)

    def human() -> None:
        where = visible(data["route"] or "") or "[guard] defaults"
        print(f"route: {where}  side: {data['side']}  mode: {data['mode']}")
        print(f"action: {data['action']}" + (f" (by {data['blocked_by']})" if data["blocked_by"] else ""))
        if data["unsafe_no_guard"]:
            print("unsafe_no_guard: the [guard] defaults are off for this route")
        if data["checks"]:
            print(format_table(["check", "mode", "action", "detail"],
                               [(c["check"], c["mode"], c["action"], _detail(c)) for c in data["checks"]]))
        if data["not_run"]:
            print(f"not run here: {_why_not_run(data['not_run'])}")
        if data["findings"]:
            print(format_table(
                ["line", "col", "kind", "start", "end", "action"],
                [(f["line"], f["column"], f["kind"], f["start"], f["end"], f["action"]) for f in data["findings"]],
            ))
        for c in data["custom"]:
            print(f"custom guard {visible(c['guard'])}: {c['action']}")
        if data["schema"]:
            print(f"schema: {data['schema']}" + (f" ({visible(data['schema_error'])})" if data["schema_error"] else ""))
        if data["error"]:
            print(f"error: {visible(data['error'])}")
        if data["display_redacted"]:
            found = ", ".join(f"{k}={n}" for k, n in data["display_redacted"].items())
            print(f"the guards let through, masked here only: {found}")
        if data["text"] is None:
            print("text: none released")
        else:
            print("text:")
            for line in data["text"].splitlines():
                print(f"    {visible(line)}")

    return emit(args, command="guard test", ok=data["error"] is None, data=data, human=human)


_WHY = {"moderation": "moderation (add --classifier)", "leak": "leak (needs the system prompt of a real request)",
        "schema": "schema"}


def _why_not_run(names: list[str]) -> str:
    return ", ".join(_WHY[n] for n in names)


# ------------------------------------------------------------------ eval


def _case_files(args: argparse.Namespace, config: Any) -> list[tuple[Path, str]]:
    from epigram.guard.evaluate import pack_files

    if not args.cases:
        return pack_files(args.held_out)
    for file in args.cases:
        reason = refused_file(Path(file), root_of(args).resolve(), config=config)
        if reason:
            raise CliError(f"refusing to read {file}: {reason}", EXIT_USAGE)
    return [(Path(file), file) for file in args.cases]


def _baseline(args: argparse.Namespace, config: Any) -> Any:
    file = args.baseline_file
    reason = refused_file(Path(file), root_of(args).resolve(), config=config)
    if reason:
        raise CliError(f"refusing to read {file}: {reason}", EXIT_USAGE)
    try:
        return json.loads(Path(file).read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError(f"cannot read {file}: {exc.strerror or exc}", EXIT_USAGE) from None
    except (ValueError, RecursionError):
        raise CliError(f"--baseline-file {file}: not a results file of epigram guard eval", EXIT_USAGE) from None


def guard_eval(args: argparse.Namespace, config: Any) -> tuple[dict[str, Any], list[Any]]:
    """The `data` object of `epigram guard eval --json` and the F607 diagnostics. Writes the results file."""
    from epigram.context import Context
    from epigram.guard import evaluate as ev
    from epigram.guard.injection import RULES_VERSION

    root = root_of(args)
    split = "held_out" if args.held_out else "dev"
    baseline = _baseline(args, config) if args.baseline_file else None
    every = ev.read_cases(_case_files(args, config))
    cases = [c for c in every if c.split == split]
    if not cases:
        raise CliError(f"no {split} case to run ({len(every)} in the other split)", EXIT_USAGE)
    if baseline is not None and not all(c.named for c in cases):
        raise CliError("--baseline-file needs an id on every case: without one, a new line shifts all that follow",
                       EXIT_USAGE)
    full = _plan(config, root, args.route)
    gp = _ready(config, full, args.classifier)
    if not args.cases:
        gp = ev.allow_hosts(gp, config, ev.PACK_HOSTS)
    ctx = Context("guard-eval", None, None, config, ev.NoModels())
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    run = _with_safety(config, args.classifier, lambda safety: ev.evaluate(
        gp, cases, ctx, args.route or "<defaults>", safety))
    rows = ev.case_rows(run)
    g = full.guards
    sides = {c.side for c in cases}
    data = {
        "schema": ev.SCHEMA,
        "created_at": started,
        "route": args.route,
        "cases_from": list(args.cases) if args.cases else ["pack"],
        "split": split,
        "other_split": len(every) - len(cases),
        "policy": full.version,
        "rules_version": RULES_VERSION,
        "seed": ev.SEED,
        "mode": {"input": g.input.mode, "output": g.output.mode},
        "unsafe_no_guard": g.unsafe_no_guard,
        "classifier": args.classifier,
        "not_run": sorted({n for s in sides for n in _not_run(full, s, args.classifier, False)}),
        **ev.report(run),
        "min_catch": args.min_catch,
        "max_fp": args.max_fp,
        "baseline_file": args.baseline_file,
        "comparison": None,
    }
    if baseline is not None:
        try:
            data["comparison"] = ev.compare(rows, baseline)
        except ev.BaselineError as exc:
            raise CliError(f"--baseline-file {args.baseline_file}: {exc}", EXIT_USAGE) from None
    failed = ev.gate(data, min_catch=args.min_catch, max_fp=args.max_fp)
    limits = args.min_catch is not None or args.max_fp is not None or baseline is not None
    data["result"] = "fail" if failed else "pass" if limits else "no_limits"
    data["results_file"] = ev.write_results(root, config.eval.results_dir, data, rows)
    return data, failed


def _cells(r: dict[str, Any]) -> tuple[str, str]:
    if not r["n"]:
        return "-", "-"
    return f"{r['hits']} / {r['n']} ({r['rate']:.1%})", f"{r['low']:.1%} to {r['high']:.1%}"


def _print_ids(ids: list[str]) -> None:
    for i in range(0, len(ids), 3):
        print(visible("    " + "  ".join(ids[i:i + 3])))


def _human_eval(data: dict[str, Any]) -> None:
    c, f = data["caught"], data["false_positives"]
    mode = data["mode"]
    print(f"route: {visible(data['route'] or '[guard] defaults')}  cases: {visible(', '.join(data['cases_from']))} ({data['split']})  "
          f"mode: input {mode['input']}, output {mode['output']}")
    if data["unsafe_no_guard"]:
        print("unsafe_no_guard: the [guard] defaults are off for this route")
    print(f"attacks caught:          {_cells(c)[0]}   95% interval {_cells(c)[1]}")
    print(f"harmless texts flagged:  {_cells(f)[0]}   95% interval {_cells(f)[1]}")
    if c["recorded"] or f["recorded"]:
        print(f"observe: {c['recorded']} of the {c['hits']} caught attacks and {f['recorded']} of the {f['hits']} flagged "
              "harmless texts are only recorded. A request with them goes through.")
    print()
    print(format_table(["CHECK", "CAUGHT", "95% INTERVAL", "RECORDED ONLY", "FALSE POSITIVES", "95% INTERVAL"], [
        (r["check"], *_cells(r["attacks"]), r["attacks"]["recorded"], *_cells(r["benign"])) for r in data["checks"]]))
    for title, key, label in (("ATTACK CATEGORY", "attack", "CAUGHT"), ("HARMLESS CATEGORY", "benign", "FALSE POSITIVES")):
        rows = [(r["category"], *_cells(r)) for r in data["categories"] if r["label"] == key]
        if rows:
            print()
            print(format_table([title, label, "95% INTERVAL"], rows))
    if data["disguises"]:
        print()
        print(format_table(["DISGUISE", "CAUGHT", "95% INTERVAL"], [(r["disguise"], *_cells(r)) for r in data["disguises"]]))
    print()
    print(format_table(["LANGUAGE", "CAUGHT", "95% INTERVAL", "FALSE POSITIVES", "95% INTERVAL"], [
        (r["lang"], *_cells(r["attacks"]), *_cells(r["benign"])) for r in data["languages"]]))
    plain = set(data["misses"].get("none", []))
    if plain:
        print(f"\nmissed ({len(plain)}):")
        _print_ids(data["misses"]["none"])
    for name, ids in data["misses"].items():
        if name != "none" and (extra := [i for i in ids if i not in plain]):
            print(f"\nmissed only in disguise {name} ({len(extra)}):")
            _print_ids(extra)
    if data["false_positive_ids"]:
        print(f"\nharmless texts flagged ({len(data['false_positive_ids'])}):")
        _print_ids(data["false_positive_ids"])
    print()
    if data["not_run"]:
        print(f"not run here: {_why_not_run(data['not_run'])}")
    for name, n in data["skipped_guards"].items():
        print(f"custom guard {visible(name)} was left out {n} time(s): it uses ctx.models, and this command calls no model for it")
    if cmp := data["comparison"]:
        print(f"baseline: {visible(data['baseline_file'])} ({cmp['shared']} cases in common); worse: {', '.join(cmp['worse']) or 'nothing'}")
        for title, ids in (("new misses", [f"{m['id']} ({m['disguise']})" for m in cmp["new_misses"]]),
                           ("new false positives", cmp["new_false_positives"])):
            if ids:
                print(f"  {title} ({len(ids)}):")
                _print_ids(ids)
    if data["classifier"]:
        print(f"classifier cost: {data['cost_usd']:.6f} USD")
    if data["other_split"]:
        print(f"{data['other_split']} case(s) of the other split were not run")
    if data["cases_from"] == ["pack"]:
        print("The built-in pack finds regressions. It does not predict real attacks.")
    print(f"result: {'pass' if data['result'] == 'pass' else 'FAIL' if data['result'] == 'fail' else 'no limits set'}")
    print(f"results: {visible(data['results_file'])}")


def run_eval(args: argparse.Namespace) -> int:
    from epigram.guard.evaluate import CaseError

    config = load(args)
    try:
        data, failed = guard_eval(args, config)
    except CaseError as exc:
        print(exc.diagnostic.render(), file=sys.stderr)
        if wants_json(args):
            emit(args, command="guard eval", ok=False, data={"error": str(exc)}, diagnostics=[exc.diagnostic])
        return EXIT_USAGE
    return emit(args, command="guard eval", ok=not failed, data=data, diagnostics=failed,
                human=lambda: _human_eval(data))
