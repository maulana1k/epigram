"""`/evals`: the stored results of `epigram eval`, the suites of the project, and a run of one suite inside this server.

`epigram eval` starts an app of its own and needs the data directory, which `epigram dev` holds. So a run started here
uses the app that is running. It is one task: a second one is refused, `cancel` stops it, and it ends with the server.
It writes a results file like the command does, unless it was cancelled."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import EpigramError, HTTPError
from epigram.studio.api._body import read_body
from epigram.studio.api._common import Endpoint
from epigram.studio.api.routes import offered_tools

if TYPE_CHECKING:
    from epigram.app import Epigram

log = logging.getLogger("epigram.studio")

EVAL_RUNS_LIMIT = 100  # results files listed on the Evals page
MAX_REPEATS = 100


class Choice(BaseModel):
    """What to run, as the options of `epigram eval`."""

    model_config = ConfigDict(extra="forbid")

    suite: str
    model: str | None = None
    prompt: str | None = None
    baseline: str | None = None
    repeats: int = Field(1, ge=1, le=MAX_REPEATS)


class Start(Choice):
    max_cost_usd: float | None = Field(None, ge=0)
    confirm_calls: int | None = None  # the number of paid calls the person saw and accepted


class _Job:
    """The run that is going on, or the last one of this process."""

    def __init__(self, suite: str, total: int) -> None:
        self.suite, self.total, self.done, self.cost = suite, total, 0, 0.0
        self.state, self.started = "running", time.time()
        self.finished: float | None = None
        self.capped = False  # the cost limit ended it early
        self.file: str | None = None
        self.result: str | None = None
        self.error: str | None = None
        self.report: Any = None
        self.task: asyncio.Task[None] | None = None

    def scored(self, case: Any) -> None:
        self.done += 1
        self.cost += case.cost_usd

    def json(self) -> dict[str, Any]:
        return {"suite": self.suite, "state": self.state, "done": self.done, "total": self.total, "cost_usd": self.cost,
                "started_at": self.started, "finished_at": self.finished, "file": self.file, "result": self.result,
                "error": self.error, "capped": self.capped, **self._outcome()}

    def _outcome(self) -> dict[str, Any]:
        """What the page needs to say how a finished run ended, next to `result`."""
        r = self.report
        return {} if r is None else {"passed": r.candidate.passed, "cases": len(r.candidate.cases),
                                     "min_score": r.min_score, "baseline": r.baseline is not None}


def routes(app: Epigram) -> list[Endpoint]:
    job: _Job | None = None

    async def api_evals(request: Request) -> Response:
        """Summaries of the stored `epigram eval` results files, newest first. Never runs an eval."""
        from epigram.mcp.tools import eval_results_dir, list_eval_runs

        suite = request.query_params.get("suite") or None
        runs, unreadable = await asyncio.to_thread(
            list_eval_runs, eval_results_dir(app.root, app.config), suite, EVAL_RUNS_LIMIT)
        return JSONResponse({"results_dir": app.config.eval.results_dir, "runs": runs, "unreadable": unreadable})

    async def api_evals_run(request: Request) -> Response:
        """One results file as written by `epigram eval`, model outputs included (as stored per `log_prompts`)."""
        from epigram.mcp.tools import ToolError, eval_results_dir, eval_run

        try:
            run = await asyncio.to_thread(eval_run, eval_results_dir(app.root, app.config),
                                          request.query_params.get("file") or "")
        except ToolError as exc:
            raise HTTPError(404, "not_found", str(exc)) from None
        return JSONResponse({"run": run})

    async def api_evals_suites(request: Request) -> Response:
        models = [{"name": n, "provider": m.provider, "hosted": bool(_hosted(app, n))} for n, m in app.config.models.items()]
        return JSONResponse({"suites": await asyncio.to_thread(_suites, app), "models": models,
                             "max_cost_usd": app.config.eval.max_cost_usd, "margin": app.config.eval.margin})

    async def api_evals_plan(request: Request) -> Response:
        """What a run would call. Reads the suite again and calls nothing."""
        choice = await read_body(app, request, Choice)
        return JSONResponse((await asyncio.to_thread(_plan, app, choice))[2])

    async def api_evals_current(request: Request) -> Response:
        return JSONResponse({"job": job.json() if job is not None else None})

    async def api_evals_start(request: Request) -> Response:
        nonlocal job
        choice = await read_body(app, request, Start)
        suite, picked, plan = await asyncio.to_thread(_plan, app, choice)
        if job is not None and job.state == "running":  # no await between this check and the new job
            raise HTTPError(409, "run_conflict", f"an eval of {job.suite!r} is running; wait for it or cancel it")
        if plan["paid_calls"] and choice.confirm_calls != plan["paid_calls"]:
            raise HTTPError(422, "invalid_request", "this run calls hosted models: send confirm_calls with the "
                            f"paid_calls of the plan ({plan['paid_calls']} now)")
        job = new = _Job(suite.name, plan["cases"])
        new.task = asyncio.create_task(_work(app, new, suite, picked, choice), name=f"epigram-eval-{suite.name}")
        return JSONResponse({"job": new.json()}, status_code=202)

    async def api_evals_cancel(request: Request) -> Response:
        if job is None or job.task is None or job.state != "running":
            raise HTTPError(409, "run_conflict", "no eval is running")
        await _stop(job)
        return JSONResponse({"job": job.json()})

    async def stop_with_the_server() -> None:  # before the store and the models close
        if job is not None:
            await _stop(job)

    app.on_shutdown(stop_with_the_server)
    return [
        Endpoint("GET", "/evals", api_evals),
        Endpoint("GET", "/evals/run", api_evals_run),
        Endpoint("GET", "/evals/suites", api_evals_suites),
        Endpoint("POST", "/evals/plan", api_evals_plan),
        Endpoint("GET", "/evals/current", api_evals_current),
        Endpoint("POST", "/evals/start", api_evals_start),
        Endpoint("POST", "/evals/cancel", api_evals_cancel),
    ]


async def _stop(job: _Job) -> None:
    if job.task is not None and not job.task.done():
        job.task.cancel()
        await asyncio.wait([job.task])
        if job.state == "running":  # cancelled before its first step
            job.state, job.finished = "cancelled", time.time()


async def _work(app: Epigram, job: _Job, suite: Any, picked: dict[str, Any], choice: Start) -> None:
    from epigram.cli.cmd_eval import run_on

    try:
        report = await run_on(app, app.root, suite, picked, repeats=choice.repeats, max_cost_usd=choice.max_cost_usd,
                              on_case=job.scored)
        job.report, job.cost, job.result = report, report.cost_usd, report.result
        job.capped = any(side is not None and side.stopped_at_cap for side in (report.candidate, report.baseline))
        job.file = report.results_file.rsplit("/", 1)[-1]
        job.state = "done"
    except asyncio.CancelledError:
        job.state = "cancelled"  # the task ends here: nobody waits for its exception
    except EpigramError as exc:  # for example vars that do not match the prompt version
        job.state, job.error = "failed", str(exc)
    except Exception as exc:
        log.exception("the eval of %s failed", suite.name)
        job.state, job.error = "failed", f"{type(exc).__name__}. The terminal of epigram dev has the details"
    finally:
        job.finished = time.time()


def _hosted(app: Epigram, name: str) -> list[str]:
    """The hosted models that can answer for `name`: itself, its fallbacks and canary."""
    from epigram import config

    return config._hosted(name, {n: {"provider": m.provider, "fallback": m.fallback, "canary": m.canary}
                                 for n, m in app.config.models.items()})


def _suites(app: Epigram) -> list[dict[str, Any]]:
    """Every suite in `evals/` as on disk now. One that cannot run has `error`."""
    from epigram.evals.suite import SUITE_DIR, SuiteError, discover_suites, parse_suite

    versions: dict[str, list[str]] = {}
    for p in app.prompts or ():
        versions.setdefault(p.name, []).append(p.ref)
    out = []
    for name in discover_suites(app.root):
        row: dict[str, Any] = {"name": name, "file": f"{SUITE_DIR}/{name}.toml", "error": None}
        try:
            s = parse_suite(app.root, name)
        except SuiteError as exc:
            d = exc.diagnostic
            out.append({**row, "file": d.file or row["file"], "line": d.line, "error": str(exc)})
            continue
        out.append({**row, "target": s.target, "cases": len(s.cases), "model": s.model, "judge_model": s.judge_model,
                    "similarity_model": s.similarity_model, "min_score": s.min_score, "scorers": sorted(s.scorers()),
                    "versions": versions.get(s.prompt or "", [])})
    return out


def _plan(app: Epigram, choice: Choice) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """The suite, what `run_on` gets, and the calls the run makes for the page: one row per model, `paid_calls` for
    those that a hosted model answers. The count is exact for a prompt suite. A route decides itself how often it calls
    which model, so its requests count as paid when any model of the app is hosted."""
    from epigram.cli._common import CliError
    from epigram.cli.cmd_eval import resolve
    from epigram.evals.runner import is_mock
    from epigram.evals.suite import SuiteError, check_vars, parse_suite

    try:
        suite = parse_suite(app.root, choice.suite)
        picked = resolve(app, suite, choice.model, choice.prompt, choice.baseline)
        sides = [app.prompts.resolve(ref) for ref in (picked["prompt"], picked["baseline"]) if ref]
        for prompt in sides:
            check_vars(suite, prompt)
    except (SuiteError, CliError, LookupError) as exc:
        raise HTTPError(422, "invalid_request", str(exc)) from None
    n_sides = len(sides) or 1
    runs = choice.repeats * n_sides
    mock = is_mock(app.config, suite, picked["model"])
    rows, notes = [], []

    def add(model: str, calls: int, what: str) -> None:
        if calls:
            rows.append({"model": "mock" if mock else model, "calls": calls, "what": what,
                         "provider": "mock" if mock else app.config.models[model].provider,
                         "hosted": [] if mock else _hosted(app, model)})

    n = len(suite.cases) * runs
    if suite.route is not None:
        spec = next(s for s in app.routes if s.path == suite.route and s.method == "post")
        add(spec.options["model"], n, "answers")
        elsewhere = sorted(m for m, c in app.config.models.items() if m in _hosted(app, m))
        if not mock and not rows[0]["hosted"] and elsewhere:
            rows[0]["hosted"] = elsewhere
            notes.append(f"The code of the route may also call {', '.join(elsewhere)}.")
        if not mock and (tools := offered_tools(app, spec)):
            notes.append(f"The route can start tools: {', '.join(tools)}. One that changes data waits for approval, and "
                         "its case then has no answer to score.")
        notes.append("The code of the route runs for real. Only its model calls are scripted." if mock else
                     "Each request goes through the whole route, which can call its model more than once.")
    else:
        add(picked["model"], n, "answers")
    for scorer, model, what in (("llm_judge", suite.judge_model, "judgements"),
                                ("similarity", suite.similarity_model, "embeddings")):
        if model is not None:
            add(model, runs * sum(e.scorer == scorer for c in suite.cases for e in c.expect), what)
    return suite, picked, {
        "suite": suite.name, "cases": len(suite.cases) * n_sides, "calls": rows, "notes": notes,
        "paid_calls": sum(r["calls"] for r in rows if r["hosted"]),
        "max_cost_usd": app.config.eval.max_cost_usd,
    }
