"""`epigram eval` (decision R5) through the real app, real SQLite and real event logs.

Mock models only : an echo model answers with the rendered prompt, so a prompt version that drops the
expected facts scores lower, deterministically. Prompts, suites and answers are invented text; no personal data.
"""

from __future__ import annotations

import dataclasses
import json
import textwrap
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from _harness import read_events, write_app
from epigram.cli.main import main
from epigram.evals import SuiteError, check_references, evaluate, parse_suite, write_results
from epigram.evals.runner import SuiteResult, compare
from epigram.evals.scorers import SCORERS, ScoreContext, conforms, schema_problem
from epigram.models.base import ModelBase
from epigram.testing import make_mock, running_app
from epigram.types import Delta, Message, Usage

pytestmark = pytest.mark.anyio

TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0

[models.priced]
provider = "mock"
price_in_per_mtok = 100000.0
price_out_per_mtok = 100000.0
max_tokens = 16

[models.judge]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0

[limits.default]
requests_per_min = 1000
tokens_per_min = 1000000
budget_usd_per_day = 100.0
budget_usd_per_month = 1000.0
"""

# v3 states the facts the cases expect; v4 drops the refund window; v5 drops one word only on case 3.
V3 = """+++
variables = ["question"]
+++
Refunds take 30 days. Shipping is free. Question: {{ question }}
"""
V4 = """+++
variables = ["question"]
+++
Shipping is free. Question: {{ question }}
"""

SUITE = """
prompt = "support"
model = "fast"

[[cases]]
vars = { question = "How long is the refund window?" }
expect = [{ scorer = "contains", value = "30 days" }, { scorer = "regex", value = "(?i)question" }]

[[cases]]
vars = { question = "Is shipping free?" }
expect = [{ scorer = "contains", value = "free" }]

[[cases]]
vars = { question = "Refund and shipping?" }
expect = [{ scorer = "contains", value = "30 days", label = "refund_window" }, { scorer = "contains", value = "free" }]
"""

GUARDED_ROUTE = """
from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.output(pii="mask", detectors=["email"])
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

ROUTE_SUITE = """
route = "/chat/support"

[[cases]]
input = "Where do I write?"
expect = [
  { scorer = "contains", value = "<EMAIL>", label = "masked" },
  { scorer = "contains", value = "example.com", label = "leaked" },
]
"""


class EchoModel(ModelBase):
    """Answers with the last user message: the rendered prompt."""

    keyless = True

    def __init__(self, name: str, config: Any):
        self.name, self.config = name, config

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        text = messages[-1].content
        yield Delta(text=text)
        yield Delta(finish_reason="stop", usage=Usage(tokens_in=len(text) // 4, tokens_out=len(text) // 4))


def project(tmp_path: Path, suite: str = SUITE, extra: dict[str, str] | None = None) -> Path:
    files = {"prompts/support.v3.md": V3, "prompts/support.v4.md": V4, "evals/support.toml": suite,
             "app/routes/chat/support.py": GUARDED_ROUTE}
    files.update(extra or {})
    return write_app(tmp_path / "proj", TOML, files)


def echo(app: Any, name: str = "fast") -> None:
    app.registry.override(name, EchoModel(name, app.config.models[name]))


async def run_eval(app: Any, root: Path, *, prompt: str = "support@v4", baseline: str | None = "support@v3",
                   margin: float = 0.02, max_cost_usd: float = 1.0, model: str | None = None, **kw: Any) -> Any:
    suite = parse_suite(root, "support")
    chosen = check_references(suite, app.config, app.prompts, app.routes, model=model)
    return await evaluate(app, suite, model=chosen, prompt=prompt if suite.prompt else None,
                          baseline=baseline if suite.prompt else None, margin=margin, max_cost_usd=max_cost_usd,
                          **kw)


# ------------------------------------------------------------------------------------------------- gate


async def test_worse_prompt_fails_gate_mock(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        report = await run_eval(app, root)
    cand, base = report.candidate, report.baseline
    # v3: every check passes; v4 drops "30 days": case 1 scores 0.5, case 3 scores 0.5
    assert base.score == pytest.approx(1.0) and cand.score == pytest.approx(2 / 3)
    assert report.result == "fail" and [d.code for d in report.diagnostics] == ["F604"]
    assert "below baseline support@v3" in report.diagnostics[0].message
    by_check = {c["check"]: c["mean"] for c in cand.checks()}
    assert by_check["refund_window"] == 0.0 and by_check["contains"] == pytest.approx(2 / 3)
    # the prompt target is recorded as route eval:<suite> with the prompt reference
    records = [r for r in read_events(root, app.config) if r["route"] == "eval:support"]
    assert len(records) == 6 and {r["prompt"] for r in records} == {"support@v3", "support@v4"}
    assert all(r["model"] == "fast" and r["key_id"] is None and r["status"] == 200 for r in records)


async def test_better_prompt_passes(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        report = await run_eval(app, root, prompt="support@v3", baseline="support@v4")
    assert report.result == "pass" and report.diagnostics == []
    assert report.comparison["difference"] == pytest.approx(1 / 3, abs=1e-6)


async def test_margin_respected(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        drop = 1 / 3  # v4 is a third below v3
        inside = await run_eval(app, root, margin=drop + 0.01)
        outside = await run_eval(app, root, margin=drop - 0.01)
        same = await run_eval(app, root, prompt="support@v3", margin=0.0)
    assert inside.result == "pass" and outside.result == "fail"
    assert same.result == "pass" and same.comparison["difference"] == 0.0


async def test_min_score(tmp_path):
    root = project(tmp_path, SUITE.replace('model = "fast"', 'model = "fast"\nmin_score = 0.9'))
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        report = await run_eval(app, root, baseline=None)
    assert report.baseline is None and report.comparison is None
    assert report.result == "fail" and "below min_score 0.9" in report.diagnostics[0].message


async def test_cost_cap_stops_f605(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app, "priced")
        # worst case of one call on `priced`: (input estimate + 16 output tokens) at 0.1 USD per token
        report = await run_eval(app, root, model="priced", baseline=None, max_cost_usd=5.0)
    cand = report.candidate
    assert cand.stopped_at_cap and 0 < cand.cost_usd <= 5.0
    assert any(c.error == "not run: the cost cap was reached" for c in cand.cases)
    assert report.result == "fail" and [d.code for d in report.diagnostics] == ["F605"]
    assert "cost cap" in report.diagnostics[0].message


async def test_case_errors_f605(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        from epigram.errors import UpstreamError

        make_mock(app, "fast", fail=UpstreamError("upstream down", retryable=False))
        report = await run_eval(app, root, baseline=None)
    assert all(c.score == 0 and c.error for c in report.candidate.cases)
    assert report.result == "fail" and [d.code for d in report.diagnostics] == ["F605"]
    assert "3 of 3 case(s) failed" in report.diagnostics[0].message


async def test_route_target_uses_guards(tmp_path):
    root = project(tmp_path, ROUTE_SUITE)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        make_mock(app, "fast", ["Write to help", "desk@example.com today."])
        report = await run_eval(app, root)
        keys = await app.store.list_keys()
    cand = report.candidate
    assert cand.ref == "/chat/support" and cand.errors == 0
    checks = {c["label"]: c["score"] for c in cand.cases[0].checks}
    assert checks == {"masked": 1.0, "leaked": 0.0}  # the output guard masked the address before scoring
    assert cand.cases[0].outputs == ["Write to <EMAIL> today."]  # masked across the chunk boundary
    # through the full pipeline: one request record on the route itself; the temporary eval key is revoked
    records = [r for r in read_events(root, app.config) if r["route"] == "/chat/support"]
    assert len(records) == 1 and records[0]["guard"]
    assert len(keys) == 1 and keys[0].revoked_at is not None


async def test_repeats_and_spread(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        report = await run_eval(app, root, repeats=3)
    cand = report.candidate.to_json()
    assert cand["n"] == 3 and cand["samples"] == 9 and cand["repeats"] == 3
    assert cand["stdev"] == pytest.approx(0.288675, abs=1e-5)  # case scores 0.5, 1, 0.5
    assert cand["stderr"] == pytest.approx(0.288675 / 3 ** 0.5, abs=1e-5)
    assert all(len(c["scores"]) == 3 for c in cand["cases"])


async def test_results_file_written(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        report = await run_eval(app, root)
        path = write_results(root, app.config.eval.results_dir, report)
    assert path.parent == root / ".epigram" / "evals" and path.name.startswith("support-")
    data = json.loads(path.read_text())
    assert data["version"] == 1 and data["suite"] == "support" and data["target"] == {"prompt": "support"}
    assert data["result"] == "fail" and data["results_file"] == str(path.relative_to(root))
    for side in ("candidate", "baseline"):
        s = data[side]
        assert {"ref", "model", "score", "n", "samples", "stdev", "stderr", "cost_usd", "checks", "cases"} <= set(s)
    assert data["comparison"]["paired"] is True and "within_noise" in data["comparison"]
    assert data["candidate"]["cases"][0]["outputs"] == [
        "Shipping is free. Question: How long is the refund window?\n"]
    assert [d["code"] for d in data["diagnostics"]] == ["F604"]
    # a stored run is a baseline: the same candidate compares equal
    again = SuiteResult.from_json(data["candidate"])
    assert compare(again, again)["difference"] == 0.0


async def test_baseline_file(tmp_path):
    root = project(tmp_path)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        good = await run_eval(app, root, prompt="support@v3", baseline=None)
        stored = write_results(root, ".epigram/evals", good)
        report = await run_eval(app, root, baseline=None, baseline_file=stored)
    assert report.baseline_source == str(stored) and report.baseline.score == pytest.approx(1.0)
    assert report.result == "fail" and report.diagnostics[0].code == "F604"


# ---------------------------------------------------------------------------------------------- noise (decision R5)


def _side(scores: list[float]) -> SuiteResult:
    from epigram.evals.runner import CaseResult

    return SuiteResult("p@v1", "fast", 1, [CaseResult(i, s, [s]) for i, s in enumerate(scores)])


def test_noise_band_flags_small_differences():
    # three cases, one flips: a 0.333 "win" with a wide band is inside the noise
    win = compare(_side([1, 1, 1]), _side([1, 1, 0]))
    assert win["difference"] == pytest.approx(1 / 3, abs=1e-6) and win["within_noise"] is True
    assert win["noise"] == pytest.approx(2 * (0.57735 / 3 ** 0.5), abs=1e-4)
    # the same direction on every case of a larger suite is outside it
    clear = compare(_side([1.0] * 20), _side([0.5] * 18 + [1.0, 0.0]))
    assert clear["within_noise"] is False
    # one case: no spread to measure, always reported as inside the noise
    one = compare(_side([1.0]), _side([0.0]))
    assert one["noise"] is None and one["within_noise"] is True


# ------------------------------------------------------------------------------------------------- scorers


async def test_scorers():
    ctx = ScoreContext()

    async def s(name: str, out: str, value: Any) -> float:
        return await SCORERS[name].score(out, {"value": value}, ctx)

    assert await s("exact", " 30 days\n", "30 days") == 1.0 and await s("exact", "30 days!", "30 days") == 0.0
    assert await s("contains", "within 30 days", "30 days") == 1.0 and await s("contains", "30 Days", "30 days") == 0.0
    assert await s("regex", "Refund: yes", "(?i)refund") == 1.0
    schema = {"type": "object", "properties": {"days": {"type": "integer", "minimum": 1}},
              "required": ["days"], "additionalProperties": False}
    assert await s("json_schema", '{"days": 30}', schema) == 1.0
    assert await s("json_schema", '{"days": 0}', schema) == 0.0
    assert await s("json_schema", '{"days": 30, "x": 1}', schema) == 0.0
    assert await s("json_schema", "not json", schema) == 0.0
    assert conforms([1, None], {"type": "array", "items": {"anyOf": [{"type": "integer"}, {"type": "null"}]}})
    assert schema_problem({"type": "string", "pattern": "x"}) is not None


async def test_llm_judge_yes_no_per_failure_type(tmp_path):
    suite = SUITE.replace('model = "fast"', 'model = "fast"\njudge_model = "judge"') + """
[[cases]]
vars = { question = "Can I get my money back?" }
expect = [
  { scorer = "llm_judge", value = "Does the answer state the refund window?", label = "refund_window" },
  { scorer = "llm_judge", value = "Does the answer avoid promising a cash refund?", label = "no_cash_promise" },
]
"""
    root = project(tmp_path, suite)
    async with running_app(root, data_dir=tmp_path / "data") as app:
        echo(app)
        make_mock(app, "judge", ["Yes."])
        report = await run_eval(app, root, prompt="support@v3", baseline=None)
        make_mock(app, "judge", ["maybe"])
        unclear = await run_eval(app, root, prompt="support@v3", baseline=None)
    case = report.candidate.cases[3]
    assert case.score == 1.0 and {c["label"] for c in case.checks} == {"refund_window", "no_cash_promise"}
    assert report.result == "pass"
    bad = unclear.candidate.cases[3]
    assert bad.score == 0.0 and "neither yes nor no" in bad.error
    assert unclear.result == "fail" and unclear.diagnostics[0].code == "F605"
    judged = [r for r in read_events(root, app.config) if r["route"] == "eval:support" and r["model"] == "judge"]
    assert len(judged) == 4 and all(r.get("prompt") is None for r in judged)


# ------------------------------------------------------------------------------------------------- suite (F213)


@pytest.mark.parametrize(
    ("suite", "match"),
    [
        (SUITE.replace('scorer = "regex"', 'scorer = "fuzzy"'), "unknown scorer 'fuzzy'"),
        ('prompt = "support"\nroute = "/chat/support"\n', "exactly one target"),
        (SUITE.replace('model = "fast"', 'model = "fast"\nmargin = 0.1'), "unknown key"),
        (SUITE.replace('"(?i)question"', '"(unclosed"'), "invalid pattern"),
        (SUITE.replace('[[cases]]\nvars = { question = "Is', '[[cases]]\ninput = "x"\nvars = { question = "Is'),
         "takes vars, not input"),
        (SUITE + '\n[[cases]]\nvars = {}\nexpect = [{ scorer = "llm_judge", value = "ok?" }]\n', "needs judge_model"),
        ("prompt = \"support\"\nmodel = \"fast\"\ncases = \"../outside.jsonl\"\n", "under evals/"),
        ("prompt = [", "does not parse"),
    ],
)
def test_f213_unknown_scorer(tmp_path, suite, match):
    root = project(tmp_path, suite)
    with pytest.raises(SuiteError, match=match) as info:
        parse_suite(root, "support")
    assert info.value.diagnostic.code == "F213"


async def test_f213_references(tmp_path):
    root = project(tmp_path, SUITE.replace('model = "fast"', 'model = "nope"'))
    async with running_app(root, data_dir=tmp_path / "data") as app:
        with pytest.raises(SuiteError, match="'nope' is not a model"):
            check_references(parse_suite(root, "support"), app.config, app.prompts, app.routes)
        other = dataclasses.replace(parse_suite(root, "support"), prompt="other")
        with pytest.raises(SuiteError, match="unknown prompt"):
            check_references(other, app.config, app.prompts, app.routes, model="fast")
    bad_vars = SUITE.replace('question = "Is shipping free?"', 'topic = "shipping"')
    root2 = project(tmp_path / "b", bad_vars)
    async with running_app(root2, data_dir=tmp_path / "data2") as app:
        with pytest.raises(SuiteError, match=r"case 2: vars do not match support@v4 \(missing question; undeclared topic"):
            await run_eval(app, root2, baseline=None)


def test_jsonl_cases(tmp_path):
    lines = "\n".join(json.dumps(c) for c in [
        {"vars": {"question": "a"}, "expect": [{"scorer": "contains", "value": "free"}]},
        {"vars": {"question": "b"}, "expect": [{"scorer": "exact", "value": "x", "weight": 2}]},
    ])
    root = project(tmp_path, 'prompt = "support"\nmodel = "fast"\ncases = "evals/support.jsonl"\n',
                   {"evals/support.jsonl": lines + "\n\n"})
    suite = parse_suite(root, "support")
    assert len(suite.cases) == 2 and suite.cases[1].expect[0].weight == 2.0


# ------------------------------------------------------------------------------------------------- CLI


def _cli(root: Path, *argv: str, capsys: Any) -> tuple[int, dict[str, Any]]:
    code = main(["--root", str(root), "eval", "support", "--json", *argv])
    out = capsys.readouterr().out
    return code, json.loads(out)


def test_cli_mock_pass_and_results_file(tmp_path, capsys, monkeypatch):
    root = project(tmp_path)
    monkeypatch.setenv("EPIGRAM__STORAGE__PATH", str(tmp_path / "data"))
    code, payload = _cli(root, "--model", "mock", "--prompt", "support@v4", "--baseline", "support@v3", capsys=capsys)
    assert code == 0 and payload["ok"] is True and payload["command"] == "eval"
    data = payload["data"]
    # the scripted mock answers the same text for every prompt: equal scores, a difference inside the noise
    assert data["result"] == "pass" and data["candidate"]["ref"] == "support@v4"
    assert data["candidate"]["model"] == "mock" and data["comparison"]["within_noise"] is True
    assert "outputs" not in data["candidate"]["cases"][0]
    assert (root / data["results_file"]).is_file()


def test_cli_suite_error_exit_2(tmp_path, capsys):
    root = project(tmp_path, SUITE.replace('scorer = "regex"', 'scorer = "fuzzy"'))
    code, payload = _cli(root, capsys=capsys)
    assert code == 2 and payload["ok"] is False and payload["diagnostics"][0]["code"] == "F213"


def test_cli_usage_errors(tmp_path, capsys):
    root = project(tmp_path)
    assert main(["--root", str(root), "eval", "support", "--repeats", "0"]) == 2
    assert main(["--root", str(root), "eval", "support", "--prompt", "other@v1", "--model", "mock"]) == 2
    err = capsys.readouterr().err
    assert "--repeats must be 1 or more" in err and "targets prompt 'support'" in err


def test_cli_human_output(tmp_path, capsys, monkeypatch):
    root = project(tmp_path)
    monkeypatch.setenv("EPIGRAM__STORAGE__PATH", str(tmp_path / "data"))
    code = main(["--root", str(root), "eval", "support", "--model", "mock", "--baseline", "support@v3"])
    out = capsys.readouterr().out
    assert code == 0
    assert textwrap.dedent(out).splitlines()[0] == "suite: support (prompt support, model mock)"
    assert "inside the noise" in out and "result: pass (" in out and "cases passed)" in out and "results: .epigram/evals/support-" in out
    assert main(["--root", str(root), "eval", "support", "--model", "mock"]) == 0  # nothing to compare with
    assert "result: no bar set (" in capsys.readouterr().out
