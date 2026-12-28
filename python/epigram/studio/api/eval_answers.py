"""`GET /evals/answers` and `GET /evals/diff`: the answers of one results file, candidate next to baseline.

The scores, the answers and the errors come from the results file. It does not hold two things, which are looked up:

- what a case asks and expects. It is in the suite, and shown only when the checks of the suite still match the run;
- the answers of a baseline that came from another results file (`--baseline-file`). They are read from that file, when it
  is in the project and still has the same scores.
"""

from __future__ import annotations

import asyncio
import difflib
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram

EPS = 1e-6  # scores are stored with six decimals
MAX_WORDS = 3000  # of one answer; a longer one is compared line by line
MAX_LINES = 5000


def routes(app: Epigram) -> list[Endpoint]:
    async def api_answers(request: Request) -> Response:
        return JSONResponse(await asyncio.to_thread(answers, app, request.query_params.get("file") or ""))

    async def api_diff(request: Request) -> Response:
        """The two answers of one case and repeat as pieces of text: `=` in both, `-` in the baseline, `+` in the
        candidate."""
        q = request.query_params
        case, repeat = _number(q.get("case"), "case"), _number(q.get("repeat") or "0", "repeat")

        def work() -> dict[str, Any]:
            run = answers(app, q.get("file") or "")
            found = next((c for c in run["cases"] if c["index"] == case), None)
            sides = [(found or {}).get(side) for side in ("baseline", "candidate")]
            texts = [s["answers"][repeat]["text"] if s is not None and repeat < len(s["answers"]) else None for s in sides]
            if None in texts:
                raise HTTPError(404, "not_found", "this case does not have two answers to compare")
            return diff(*texts)

        return JSONResponse(await asyncio.to_thread(work))

    return [
        Endpoint("GET", "/evals/answers", api_answers),
        Endpoint("GET", "/evals/diff", api_diff),
    ]


def _number(raw: str | None, name: str) -> int:
    if not raw or not (raw.isascii() and raw.isdigit() and len(raw) < 10):
        raise HTTPError(422, "invalid_request", f"{name} must be a number")
    return int(raw)


def answers(app: Epigram, file: str) -> dict[str, Any]:
    from epigram.mcp.tools import ToolError, eval_results_dir, eval_run

    try:
        run = eval_run(eval_results_dir(app.root, app.config), file)
    except ToolError as exc:
        raise HTTPError(404, "not_found", str(exc)) from None
    candidate, baseline = _cases(run["candidate"]), _cases(run.get("baseline"))
    source, notes = run.get("baseline_source"), []
    if baseline and source not in (None, "run"):
        stored = _stored(app, str(source), run, baseline)
        if stored is None:
            notes.append(f"The answers of the baseline are not in this file. It names {source}, which is gone or has changed")
        for index, case in (stored or {}).items():
            baseline[index]["outputs"] = case.get("outputs")
    asked = _asked(app, run, candidate)
    if asked is None:
        notes.append("The suite is gone or has changed since this run, so the questions are not shown")
    return {"file": file, "suite": run.get("suite"), "baseline": bool(run.get("baseline")), "notes": notes,
            "cases": [_pair(i, c, baseline.get(i), (asked or {}).get(i)) for i, c in candidate.items()]}


def _cases(side: Any) -> dict[int, dict[str, Any]]:
    cases = side.get("cases") if isinstance(side, dict) else None
    return {c["index"]: c for c in cases or () if isinstance(c, dict) and isinstance(c.get("index"), int)}


def _stored(app: Epigram, source: str, run: dict[str, Any], baseline: dict[int, dict[str, Any]]) -> dict[int, dict[str, Any]] | None:
    """The cases of the results file that was the baseline. Never a file outside the project."""
    from epigram.mcp.tools import ToolError, eval_run

    path = (app.root / source).resolve()
    if not path.is_relative_to(app.root.resolve()):
        return None
    try:
        found = eval_run(Path(path.parent), path.name)
    except ToolError:
        return None
    cases = _cases(found["candidate"])
    same = found.get("suite") == run.get("suite") and {i: c.get("score") for i, c in cases.items()} == {i: c.get("score") for i, c in baseline.items()}
    return cases if same else None


def _asked(app: Epigram, run: dict[str, Any], candidate: dict[int, dict[str, Any]]) -> dict[int, Any] | None:
    from epigram.evals.suite import SuiteError, parse_suite

    try:
        suite = parse_suite(app.root, str(run.get("suite")))
    except SuiteError:
        return None
    cases = {c.index: c for c in suite.cases}

    def fits(i: int, c: dict[str, Any]) -> bool:
        return i in cases and [(e.check, e.scorer) for e in cases[i].expect] == [(k.get("label"), k.get("scorer")) for k in _checks(c)]

    if suite.target != run.get("target") or cases.keys() != candidate.keys() or not all(fits(i, c) for i, c in candidate.items()):
        return None
    return cases


def _checks(case: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [k for k in (case or {}).get("checks") or () if isinstance(k, dict)]


def _pair(index: int, c: dict[str, Any], b: dict[str, Any] | None, asked: Any) -> dict[str, Any]:
    """One case: `change` is `better` or `worse` by its score, `changed` whether an answer differs, None when unknown."""
    one, two = _side(c), _side(b) if b is not None else None
    change, changed = None, None
    if two is not None:
        by = one["score"] - two["score"]
        change = "better" if by > EPS else "worse" if by < -EPS else None
        pairs = [(x["text"], y["text"]) for x, y in zip(one["answers"], two["answers"], strict=False)]
        differs = any(x != y for x, y in pairs if x is not None and y is not None)
        known = pairs and len(one["answers"]) == len(two["answers"]) and all(x is not None and y is not None for x, y in pairs)
        changed = True if differs else False if known else None
    old = {(k.get("label"), k.get("scorer"), n): k.get("score") for n, k in enumerate(_checks(b))}
    return {
        "index": index, "change": change, "changed": changed, "candidate": one, "baseline": two,
        "input": asked.input if asked is not None else None, "vars": dict(asked.vars) if asked is not None and asked.vars else None,
        "checks": [{"label": k.get("label"), "scorer": k.get("scorer"), "score": k.get("score"), "baseline": old.get((k.get("label"), k.get("scorer"), n)),
                    "value": asked.expect[n].value if asked is not None else None} for n, k in enumerate(_checks(c))],
    }


def _side(c: dict[str, Any]) -> dict[str, Any]:
    outputs, scores = c.get("outputs") or [], c.get("scores") or []
    return {"score": float(c.get("score") or 0), "error": c.get("error"),
            "answers": [{"text": o, "score": scores[i] if i < len(scores) else None} for i, o in enumerate(outputs)]}


# ------------------------------------------------------------------ the difference


def diff(old: str, new: str) -> dict[str, Any]:
    """An answer is often one long line, where a line by line diff such as that of two prompts shows only that
    everything changed. So the words are compared, and lines only when the text is very long."""
    by, a, b = "words", _words(old), _words(new)
    if max(len(a), len(b)) > MAX_WORDS:
        by, a, b = "lines", old.splitlines(keepends=True), new.splitlines(keepends=True)
        if max(len(a), len(b)) > MAX_LINES:
            return {"by": None, "parts": []}
    parts: list[list[str]] = []
    for op, i, j, k, m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        for sign, text in (("=", "".join(a[i:j])),) if op == "equal" else (("-", "".join(a[i:j])), ("+", "".join(b[k:m]))):
            if text:
                parts.append([sign, text])
    return {"by": by, "parts": parts}


def _words(text: str) -> list[str]:
    return re.findall(r"\S+\s*|\s+", text)
