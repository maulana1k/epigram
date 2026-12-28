"""Eval runner (decisions R4 and R5).

`run_suite` runs one prompt version (or the route) over every case `repeats` times inside a started app and scores each
output. `evaluate` runs the candidate, then the baseline (or reads a stored run), compares them and builds the report
that `epigram eval` prints and writes to `[eval] results_dir`.

Targets:

- prompt: each case's `vars` render the prompt version; the text goes to the model as one user message through the
  metered model layer (`ctx.models`: input caps, output cap, cost), recorded in the event log as route `eval:<suite>`
  with the prompt reference. Local models run with temperature 0 and a fixed seed.
- route: each case's `input` is posted in-process to the route as a JSON (non-streaming) request through the full
  pipeline, guards included, with a temporary API key of tenant `eval` that is revoked when the run ends.

Cost: the run stops before a call whose worst case (decision R5) would take the spend over `max_cost_usd`, and on a route
target once the spend reached it; the cases not run count as errors (F605).

Honest gates: each side reports its sample size and spread; a comparison reports the difference, the noise band
(two standard errors of the paired per-case differences, about a 95% interval) and whether the difference is inside it.
A difference inside the noise is reported, not hidden; the gate itself stays `candidate < baseline - margin`.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from epigram.diagnostics import Diagnostic
from epigram.evals.scorers import JUDGE_INSTRUCTIONS, SCORERS, ScoreContext
from epigram.evals.suite import BUILTIN_MOCK, Case, Suite, SuiteError, check_vars
from epigram.types import Message

RESULTS_VERSION = 1
EVAL_TENANT = "eval"
EVAL_SEED = 0  # local models: fixed seed so runs repeat
JUDGE_MAX_TOKENS = 8
NOISE_Z = 2.0  # noise band: this many standard errors (about 95%)
RATE_RETRIES = 3  # a route target answering 429 is retried after Retry-After, at most this many times
RATE_WAIT_CAP_S = 60.0
_EPS = 1e-9
_NOT_RUN = "not run: the cost cap was reached"


# ------------------------------------------------------------------------------------------------------ results
@dataclass
class CaseResult:
    index: int
    score: float = 0.0
    scores: list[float] = field(default_factory=list)  # one per repeat
    checks: list[dict[str, Any]] = field(default_factory=list)  # per expect: label, scorer, weight, score
    error: str | None = None
    outputs: list[str | None] = field(default_factory=list)
    cost_usd: float = 0.0

    def to_json(self, outputs: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "index": self.index, "score": round(self.score, 6), "scores": [round(s, 6) for s in self.scores],
            "checks": self.checks, "error": self.error, "cost_usd": round(self.cost_usd, 9),
        }
        if outputs:
            out["outputs"] = self.outputs
        return out


@dataclass
class SuiteResult:
    """One run of a suite: a prompt version (`ref` "support@v3"), or the route (`ref` "/chat/support")."""

    ref: str
    model: str | None
    repeats: int
    cases: list[CaseResult]
    cost_usd: float = 0.0
    stopped_at_cap: bool = False

    @property
    def score(self) -> float:
        return sum(c.score for c in self.cases) / len(self.cases) if self.cases else 0.0

    @property
    def errors(self) -> int:
        return sum(1 for c in self.cases if c.error is not None)

    @property
    def complete(self) -> bool:
        return self.errors == 0 and not self.stopped_at_cap

    def stats(self) -> dict[str, Any]:
        n = len(self.cases)
        sd = _stdev([c.score for c in self.cases])
        return {
            "n": n,
            "samples": sum(len(c.scores) for c in self.cases),
            "stdev": _r(sd),
            "stderr": _r(sd / math.sqrt(n)) if sd is not None else None,
        }

    @property
    def passed(self) -> int:
        """Cases with the full score."""
        return sum(c.score > 1 - _EPS for c in self.cases)

    def checks(self) -> list[dict[str, Any]]:
        """Mean score per check (the expect `label`, else the scorer): one line per failure type."""
        acc: dict[tuple[str, str], list[float]] = {}
        for c in self.cases:
            for ch in c.checks:
                acc.setdefault((ch["label"], ch["scorer"]), []).append(ch["score"])
        return [{"check": k[0], "scorer": k[1], "n": len(v), "mean": round(sum(v) / len(v), 6)}
                for k, v in sorted(acc.items())]

    def to_json(self, outputs: bool = True) -> dict[str, Any]:
        return {
            "ref": self.ref, "model": self.model, "score": round(self.score, 6), **self.stats(),
            "repeats": self.repeats, "errors": self.errors, "complete": self.complete,
            "stopped_at_cap": self.stopped_at_cap, "cost_usd": round(self.cost_usd, 9), "checks": self.checks(),
            "cases": [c.to_json(outputs) for c in self.cases],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> SuiteResult:
        cases = [
            CaseResult(index=int(c["index"]), score=float(c["score"]), scores=[float(s) for s in c.get("scores", [])],
                       checks=list(c.get("checks", [])), error=c.get("error"), cost_usd=float(c.get("cost_usd", 0)))
            for c in data["cases"]
        ]
        return cls(ref=str(data["ref"]), model=data.get("model"), repeats=int(data.get("repeats", 1)), cases=cases,
                   cost_usd=float(data.get("cost_usd", 0.0)), stopped_at_cap=bool(data.get("stopped_at_cap", False)))


@dataclass
class EvalReport:
    suite: str
    target: dict[str, str]
    candidate: SuiteResult
    baseline: SuiteResult | None
    baseline_source: str | None  # "run" or the stored results file
    margin: float
    min_score: float | None
    max_cost_usd: float
    comparison: dict[str, Any] | None
    result: str  # "pass" | "fail"
    diagnostics: list[Diagnostic]
    created_at: str
    results_file: str | None = None

    @property
    def has_bar(self) -> bool:
        """Whether the score decided the result. Without a baseline and a `min_score` only an incomplete run fails."""
        return self.baseline is not None or self.min_score is not None

    @property
    def cost_usd(self) -> float:
        return self.candidate.cost_usd + (self.baseline.cost_usd if self.baseline_source == "run" else 0.0)

    def to_json(self, outputs: bool = True) -> dict[str, Any]:
        return {
            "version": RESULTS_VERSION,
            "suite": self.suite,
            "target": self.target,
            "created_at": self.created_at,
            "candidate": self.candidate.to_json(outputs),
            "baseline": self.baseline.to_json(outputs) if self.baseline is not None else None,
            "baseline_source": self.baseline_source,
            "margin": self.margin,
            "min_score": self.min_score,
            "max_cost_usd": self.max_cost_usd,
            "cost_usd": round(self.cost_usd, 9),
            "comparison": self.comparison,
            "result": self.result,
            "diagnostics": [d.to_json() for d in self.diagnostics],
            "results_file": self.results_file,
        }


def _r(v: float | None) -> float | None:
    return round(v, 6) if v is not None else None


def _stdev(values: list[float]) -> float | None:
    """Sample standard deviation; None below two values."""
    n = len(values)
    if n < 2:
        return None
    mean = sum(values) / n
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))


# --------------------------------------------------------------------------------------------------------- spend
class _Spend:
    def __init__(self, cap: float, spent: float = 0.0):
        self.cap, self.spent, self.stopped = cap, spent, False

    def allow(self, worst: float = 0.0) -> bool:
        """Whether a call may start: its worst case fits under the cap, and the cap is not reached yet."""
        reached = self.spent > 0 and self.spent >= self.cap - _EPS
        if self.stopped or reached or self.spent + worst > self.cap + _EPS:
            self.stopped = True
            return False
        return True

    def add(self, usd: float) -> None:
        self.spent += max(usd, 0.0)


# -------------------------------------------------------------------------------------------------- model calls
class _Calls:
    """The model and route calls of one eval run inside a started app."""

    def __init__(self, app: Any, suite: Suite, spend: _Spend, mock: bool):
        self.app = app
        self.suite = suite
        self.spend = spend
        self.mock = mock  # --model mock: every model call goes to the scripted mock model
        self._client: Any = None
        self._key_id: str | None = None

    # -- prompt target and judges: the metered model layer, one event record per call
    def _rec(self, prompt_ref: str | None) -> tuple[Any, Any]:
        from epigram.observe.trace import Trace
        from epigram.runtime.pipeline import _Meter, _ModelsView, _Rec, new_request_id
        from epigram.runtime.policy import RoutePolicy

        p = self.app.pipeline
        rec = _Rec(request_id=new_request_id(), route=f"eval:{self.suite.name}", method="EVAL", is_ai=True)
        rec.trace = Trace(None, max_spans=self.app.config.observe.max_spans, t0=rec.t0)
        rec.trace._begin("epigram.request", None)
        rec.trace._base = 0
        rec.limit_id = f"eval:{self.suite.name}"
        rec.prompt = prompt_ref
        # The eval cost cap replaces the key budget and token bucket: evals run under no API key.
        meter = _Meter(p, rec, RoutePolicy(unsafe_no_limits=True, unsafe_no_budget=True))
        return rec, _ModelsView(p.registry, meter)

    def _worst(self, name: str, messages: list[Message], max_tokens: int | None) -> float:
        from epigram.runtime.costs import chain_worst_usd

        if self.mock:  # every call goes to the free scripted mock
            return 0.0
        config = self.app.config
        resolved = self.app.registry.get(name)
        est = resolved.estimate_tokens(messages)
        cap = config.policy.max_output_tokens
        return chain_worst_usd([config.models[n] for n in resolved.names], est, max_tokens, cap)

    def _mock(self, name: str) -> Any:
        from epigram.config import ModelConfig
        from epigram.models.mock import MockModel

        cfg = self.app.config.models.get(name)
        if cfg is None or cfg.provider != "mock":
            cfg = ModelConfig(provider="mock", price_in_per_mtok=0.0, price_out_per_mtok=0.0)
        return MockModel(name, cfg)

    async def complete(self, name: str, messages: list[Message], *, prompt_ref: str | None = None,
                       max_tokens: int | None = None) -> tuple[str, float]:
        """Text and cost of one call of model `name`. Raises `_CapReached` before a call the cap does not allow."""
        if not self.spend.allow(self._worst(name, messages, max_tokens)):
            raise _CapReached
        opts: dict[str, Any] = {}
        if max_tokens is not None:
            opts["max_tokens"] = max_tokens
        if not self.mock and self.app.config.models[name].provider == "local":
            opts.update(temperature=0.0, seed=EVAL_SEED)
        rec, view = self._rec(prompt_ref)
        rec.input_text = messages
        p = self.app.pipeline
        try:
            if self.mock:
                comp = await self._mock(name).complete(messages, **opts)
                rec.served_by = name
            else:
                m = view[name]
                rec.resolved = m.model
                comp = await m.complete(messages, **opts)
                rec.served_by = m.served_by or name
                rec.canary = m.model.canary
            if rec.spent is None:  # the scripted mock, which has no account
                rec.spend(name, comp.usage, comp.cost_usd)
            rec.finish_reason = comp.finish_reason
            rec.out_parts = [comp.text]
            return comp.text, rec.spent_usd
        except Exception as exc:
            from epigram.runtime.pipeline import map_exception

            rec.fail(map_exception(exc, rec.route))
            raise
        finally:
            rec.final_usage, rec.cost_usd = rec.spent, rec.spent_usd
            self.spend.add(rec.spent_usd)  # also of a call that failed after it produced text
            try:
                p.sink.write(p._event_record(rec))
            except Exception:  # the record is best effort, as in the pipeline
                import logging

                logging.getLogger("epigram.evals").exception("eval event record failed")

    async def embed(self, name: str, texts: list[str]) -> list[list[float]]:
        from epigram.models.base import cost_usd
        from epigram.types import Usage

        msgs = [Message(role="user", content=t) for t in texts]
        if self.mock:
            return await self._mock(name).embed(texts)
        if not self.spend.allow(self._worst(name, msgs, 0)):
            raise _CapReached
        _, view = self._rec(None)
        m = view[name]
        out = await m.embed(texts)
        served = m.served_by or name
        self.spend.add(cost_usd(self.app.config.models[served], Usage(tokens_in=m.estimate_tokens(msgs), tokens_out=0)))
        return out

    def score_context(self) -> ScoreContext:
        s = self.suite

        async def judge(question: str, output: str) -> str:
            assert s.judge_model is not None
            text = JUDGE_INSTRUCTIONS.format(question=question, output=output)
            reply, _ = await self.complete(s.judge_model, [Message(role="user", content=text)],
                                           max_tokens=JUDGE_MAX_TOKENS)
            return reply

        async def embed(texts: list[str]) -> list[list[float]]:
            assert s.similarity_model is not None
            return await self.embed(s.similarity_model, texts)

        return ScoreContext(judge=judge if s.judge_model else None, embed=embed if s.similarity_model else None)

    # -- route target: the full pipeline in-process
    async def _route_client(self) -> Any:
        if self._client is None:
            import httpx

            from epigram.runtime.auth import create_key

            raw, key = await create_key(self.app.store, EVAL_TENANT, scope="api")
            self._key_id = key.id
            self._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app.asgi()), base_url="http://epigram-eval",
                headers={"Authorization": f"Bearer {raw}"}, timeout=None,
            )
        return self._client

    async def route(self, spec: Any, text: str) -> tuple[str, float]:
        if not self.spend.allow():
            raise _CapReached
        client = await self._route_client()
        body: dict[str, Any] = (
            {"messages": [{"role": "user", "content": text}], "stream": False} if spec.kind == "chat"
            else {"prompt": text, "stream": False}
        )
        for attempt in range(RATE_RETRIES + 1):
            resp = await client.post(spec.path, json=body)
            if resp.status_code == 429 and attempt < RATE_RETRIES:
                await asyncio.sleep(min(float(resp.headers.get("retry-after") or 1), RATE_WAIT_CAP_S))
                continue
            break
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200:
            code = (data.get("error") or {}).get("code") if isinstance(data, dict) else None
            raise RuntimeError(f"the route answered HTTP {resp.status_code} {code or ''}".rstrip())
        cost = float(data.get("cost_usd") or 0.0)
        self.spend.add(cost)
        return str(data.get("text") or ""), cost

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._key_id is not None:
            await self.app.store.revoke_key(self._key_id)
            self._key_id = None


class _CapReached(Exception):
    pass


def is_mock(config: Any, suite: Suite, model: str | None) -> bool:
    """Whether every model call goes to the free scripted mock model. A route takes no other model name; on a prompt,
    `mock` may name a model of epigram.toml."""
    return model == BUILTIN_MOCK and (suite.route is not None or BUILTIN_MOCK not in config.models)


def _mock_route(app: Any, spec: Any) -> Any:
    """`--model mock` on a route target: a copy of `app` that serves only this route, with the scripted mock model in
    place of every language model. `app` itself may be serving other requests, so nothing in it changes; and the route's
    `@cache` is off, because a mock answer must not be stored under the key of a real one."""
    from starlette.applications import Starlette
    from starlette.routing import Route

    from epigram.app import path_params
    from epigram.config import LLM_PROVIDERS
    from epigram.models.mock import MockModel

    app, plan = copy.copy(app), app.container.plan_handler(spec.handler, path_params(spec.path), spec.file)
    app.registry = copy.copy(app.registry)
    app.registry._models = dict(app.registry._models)
    app.pipeline = copy.copy(app.pipeline)
    app.pipeline.registry = app.registry
    app.pipeline._caches = {(id(spec), canary): None for canary in (False, True)}
    app._app = Starlette(routes=[Route(spec.path, app._endpoint(spec, plan), methods=["POST"])])
    for name, cfg in app.config.models.items():
        if cfg.provider in LLM_PROVIDERS or (cfg.provider in app.config.providers
                                             and app.config.providers[cfg.provider].protocol != "http"):
            app.registry.override(name, MockModel(name, cfg.model_copy(update={
                "provider": "mock", "price_in_per_mtok": 0.0, "price_out_per_mtok": 0.0})))
    return app


# ------------------------------------------------------------------------------------------------------- running
async def _score(case: Case, output: str, sctx: ScoreContext) -> tuple[float, list[tuple[float, str | None]]]:
    """(weighted case score, per-expect (score, error))."""
    parts: list[tuple[float, str | None]] = []
    for e in case.expect:
        try:
            s = await SCORERS[e.scorer].score(output, {"value": e.value, "weight": e.weight, "label": e.label}, sctx)
            parts.append((min(1.0, max(0.0, float(s))), None))
        except _CapReached:
            raise
        except Exception as exc:  # noqa: BLE001  (a scorer failure is a case error, F605)
            parts.append((0.0, f"{e.check}: {exc}" if str(exc) else f"{e.check}: {type(exc).__name__}"))
    total = sum(e.weight for e in case.expect)
    return sum(e.weight * s for e, (s, _) in zip(case.expect, parts, strict=True)) / total, parts


def _error_text(exc: BaseException) -> str:
    msg = str(exc)
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


async def run_suite(
    app: Any,
    suite: Suite,
    *,
    model: str | None,
    prompt: str | None,
    repeats: int = 1,
    max_cost_usd: float = 1.0,
    spent: float = 0.0,
    redact: Callable[[str], str | None] | None = None,
    on_case: Callable[[CaseResult], None] | None = None,
) -> SuiteResult:
    """Run `suite` on one prompt version (`prompt` "support@v3"; None: the route target) and score every case.
    `spent` is what earlier runs of the same `epigram eval` already cost (one cap for the whole command). `redact`
    maps each stored output (the `[storage] log_prompts` setting); None keeps it. `on_case` gets each scored case."""
    mock = is_mock(app.config, suite, model)
    spend = _Spend(max_cost_usd, spent)
    calls = _Calls(app, suite, spend, mock)
    sctx = calls.score_context()
    keep = redact or (lambda t: t)
    spec = None
    pv = None
    if suite.route is not None:
        spec = next(r for r in app.routes if r.path == suite.route and r.method.upper() == "POST")
        if mock:
            calls.app = _mock_route(app, spec)
        ref = suite.route
    else:
        assert prompt is not None and model is not None
        from epigram.conventions.prompts import PromptNotFound

        try:
            pv = app.prompts.resolve(prompt)
        except PromptNotFound as exc:
            raise SuiteError(str(exc), suite.path) from None
        check_vars(suite, pv)
        ref = pv.ref
    results: list[CaseResult] = []
    try:
        for case in suite.cases:
            cr = CaseResult(case.index)
            checks: list[list[float]] = [[] for _ in case.expect]
            for _ in range(repeats):
                before = spend.spent
                try:
                    if spec is not None:
                        output, _cost = await calls.route(spec, case.input or "")
                    else:
                        text = pv.render(**(case.vars or {}))  # type: ignore[union-attr]
                        output, _cost = await calls.complete(model, [Message(role="user", content=text)],  # type: ignore[arg-type]
                                                             prompt_ref=ref)
                    score, parts = await _score(case, output, sctx)
                except _CapReached:
                    cr.error = cr.error or _NOT_RUN
                    cr.scores.append(0.0)
                    for lst in checks:
                        lst.append(0.0)
                    cr.cost_usd += spend.spent - before
                    continue
                except Exception as exc:  # noqa: BLE001  (a failed call counts 0, F605)
                    cr.error = cr.error or _error_text(exc)
                    cr.scores.append(0.0)
                    cr.outputs.append(None)
                    for lst in checks:
                        lst.append(0.0)
                    cr.cost_usd += spend.spent - before
                    continue
                cr.cost_usd += spend.spent - before
                cr.scores.append(score)
                cr.outputs.append(keep(output))
                for lst, (s, err) in zip(checks, parts, strict=True):
                    lst.append(s)
                    if err is not None and cr.error is None:
                        cr.error = err
            cr.score = sum(cr.scores) / len(cr.scores) if cr.scores else 0.0
            cr.checks = [
                {"label": e.check, "scorer": e.scorer, "weight": e.weight, "score": round(sum(v) / len(v), 6)}
                for e, v in zip(case.expect, checks, strict=True)
            ]
            if cr.error is not None:
                cr.error = keep(cr.error)
            results.append(cr)
            if on_case is not None:
                on_case(cr)
    finally:
        await calls.aclose()
    return SuiteResult(ref=ref, model=model, repeats=repeats, cases=results, cost_usd=spend.spent - spent,
                       stopped_at_cap=spend.stopped)


# ----------------------------------------------------------------------------------------------------- comparing
def compare(candidate: SuiteResult, baseline: SuiteResult) -> dict[str, Any]:
    """Difference and noise band. Paired by case index when both runs have the same cases."""
    diff = candidate.score - baseline.score
    by_index = {c.index: c.score for c in baseline.cases}
    paired = len(candidate.cases) == len(baseline.cases) and all(c.index in by_index for c in candidate.cases)
    noise: float | None
    if paired:
        diffs = [c.score - by_index[c.index] for c in candidate.cases]
        sd = _stdev(diffs)
        noise = NOISE_Z * sd / math.sqrt(len(diffs)) if sd is not None else None
    else:
        a, b = _stdev([c.score for c in candidate.cases]), _stdev([c.score for c in baseline.cases])
        noise = (NOISE_Z * math.sqrt(a * a / len(candidate.cases) + b * b / len(baseline.cases))
                 if a is not None and b is not None else None)
    return {
        "difference": round(diff, 6),
        "paired": paired,
        "noise": _r(noise),
        "within_noise": noise is None or abs(diff) <= noise + _EPS,
    }


def gate(candidate: SuiteResult, baseline: SuiteResult | None, margin: float,
         min_score: float | None) -> tuple[str, list[Diagnostic]]:
    diags: list[Diagnostic] = []
    failed = False
    if baseline is not None and candidate.score < baseline.score - margin - _EPS:
        failed = True
        diags.append(Diagnostic.of(
            "F604", f"{candidate.ref} scored {candidate.score:.4f}, below baseline {baseline.ref} "
            f"({baseline.score:.4f}) minus margin {margin:g}",
            hint="improve the candidate, or keep the baseline version"))
    if min_score is not None and candidate.score < min_score - _EPS:
        failed = True
        diags.append(Diagnostic.of(
            "F604", f"{candidate.ref} scored {candidate.score:.4f}, below min_score {min_score:g}",
            hint="improve the candidate, or lower min_score in the suite"))
    for side in (candidate, baseline):
        if side is None or side.complete:
            continue
        failed = True
        reasons = []
        if side.errors:
            reasons.append(f"{side.errors} of {len(side.cases)} case(s) failed with an error (scored 0)")
        if side.stopped_at_cap:
            reasons.append("the run stopped at the cost cap")
        diags.append(Diagnostic.of("F605", f"{side.ref}: run incomplete: {'; '.join(reasons)}",
                                   hint="see the case errors in the results file, or raise --max-cost-usd"))
    return ("fail" if failed else "pass"), diags


def hosted_text_warnings(app: Any, suite: Suite) -> list[Diagnostic]:
    """F805: llm_judge and similarity send each output to their model; warn when that model is hosted."""
    out = []
    for key, scorer in (("judge_model", "llm_judge"), ("similarity_model", "similarity")):
        name = getattr(suite, key)
        if name is None or scorer not in suite.scorers():
            continue
        cfg = app.config.models.get(name)
        if cfg is not None and cfg.provider not in ("local", "mock", "onnx", "python"):
            out.append(Diagnostic.of(
                "F805", f"{scorer} sends every eval output to {key} {name!r} (provider {cfg.provider!r}); outputs are "
                "not redacted first", file=str(suite.path)))
    return out


def load_baseline_file(path: Path, suite: Suite) -> SuiteResult:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise SuiteError(f"--baseline-file {path}: cannot read a results file ({exc})") from None
    if not isinstance(data, dict) or data.get("version") != RESULTS_VERSION or not isinstance(data.get("candidate"), dict):
        raise SuiteError(f"--baseline-file {path}: not an epigram eval results file (version {RESULTS_VERSION})")
    if data.get("suite") != suite.name:
        raise SuiteError(f"--baseline-file {path}: results of suite {data.get('suite')!r}, not {suite.name!r}")
    try:
        return SuiteResult.from_json(data["candidate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise SuiteError(f"--baseline-file {path}: malformed candidate section ({exc})") from None


async def evaluate(
    app: Any,
    suite: Suite,
    *,
    model: str | None,
    prompt: str | None,
    baseline: str | None = None,
    baseline_file: Path | None = None,
    margin: float,
    repeats: int = 1,
    max_cost_usd: float,
    redact: Callable[[str], str | None] | None = None,
    on_case: Callable[[CaseResult], None] | None = None,
) -> EvalReport:
    """Candidate run, then the baseline (a second run on the same cases and model, or a stored results file)."""
    created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    cand = await run_suite(app, suite, model=model, prompt=prompt, repeats=repeats, max_cost_usd=max_cost_usd,
                           redact=redact, on_case=on_case)
    base: SuiteResult | None = None
    source: str | None = None
    if baseline is not None:
        base = await run_suite(app, suite, model=model, prompt=baseline, repeats=repeats, max_cost_usd=max_cost_usd,
                               spent=cand.cost_usd, redact=redact, on_case=on_case)
        source = "run"
    elif baseline_file is not None:
        base = load_baseline_file(baseline_file, suite)
        source = str(baseline_file)
    result, diags = gate(cand, base, margin, suite.min_score)
    return EvalReport(
        suite=suite.name, target=suite.target, candidate=cand, baseline=base, baseline_source=source, margin=margin,
        min_score=suite.min_score, max_cost_usd=max_cost_usd,
        comparison=compare(cand, base) if base is not None else None, result=result,
        diagnostics=hosted_text_warnings(app, suite) + diags, created_at=created,
    )


def write_results(root: Path, results_dir: str, report: EvalReport) -> Path:
    """`<results_dir>/<suite>-<UTC time>.json` (a numbered suffix when that name exists)."""
    directory = root / results_dir
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = directory / f"{report.suite}-{stamp}.json"
    n = 2
    while path.exists():
        path = directory / f"{report.suite}-{stamp}-{n}.json"
        n += 1
    try:
        report.results_file = str(path.relative_to(root))
    except ValueError:
        report.results_file = str(path)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report.to_json(), indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path
