"""`GET /requests/{id}/case` and `POST /evals/case`: a recorded request as a case of an eval suite, to copy.

Nothing here writes a file. The text is built for the suite it goes into, and the parser of `epigram eval` reads it
together with that file before the page offers it, so what a developer pastes is a suite that loads.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram import pii
from epigram.errors import HTTPError
from epigram.studio.api._agent_text import secret_filter
from epigram.studio.api._body import read_body
from epigram.studio.api._common import Endpoint
from epigram.studio.api.requests import timeline

if TYPE_CHECKING:
    from epigram.app import Epigram

BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
PII_NAMES = {"nik": "NIK", "npwp": "NPWP", "iban": "IBAN"}


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scorer: str
    value: str  # of `json_schema`: the schema as JSON


class NewCase(BaseModel):
    """`suite`: the file it goes into. When there is no such file, `prompt` or `route` is the target of a new one."""

    model_config = ConfigDict(extra="forbid")

    suite: str
    prompt: str | None = None
    route: str | None = None
    model: str | None = None  # of the request: runs a new prompt suite, and judges in a new suite
    input: str = ""
    vars: dict[str, str] = {}
    expect: list[Check] = Field(default_factory=list, max_length=20)


def routes(app: Epigram) -> list[Endpoint]:
    async def api_offer(request: Request) -> Response:
        """What of a request fits in a case: the text, what does not come along, and the suites it can go into."""
        t = await timeline(app, request.path_params["id"])
        return JSONResponse(await asyncio.to_thread(_offer, app, t))

    async def api_case(request: Request) -> Response:
        """The text of a case, its place, and what is wrong with it."""
        body = await read_body(app, request, NewCase)
        return JSONResponse(await asyncio.to_thread(build, app, body))

    return [
        Endpoint("GET", "/requests/{id}/case", api_offer),
        Endpoint("POST", "/evals/case", api_case),
    ]


# ------------------------------------------------------------------ what fits


def _offer(app: Epigram, t: dict[str, Any]) -> dict[str, Any]:
    from epigram.evals.suite import ROUTE_KINDS

    record, route = t["record"], t["route"]
    if record is None:
        raise HTTPError(404, "not_found", "there is no record of this request")
    out: dict[str, Any] = {"why": None, "kind": route and route["kind"], "input": "", "left_out": 0, "text": t["text"],
                           "masked": False, "answer": None, "model": record.get("model"), "targets": []}
    if route is None:
        return {**out, "why": "no_route"}
    if route["kind"] not in ROUTE_KINDS or route["method"] != "POST":
        return {**out, "why": "kind"}
    if record.get("media"):
        return {**out, "why": "file"}
    clean = secret_filter(app)
    text, out["left_out"] = _last_said(record.get("input"))
    out["input"] = clean(text)
    out["masked"] = "<SECRET>" in out["input"] or any(f"<{k.upper()}>" in text for k, n in (record.get("pii") or {}).items() if n)
    if isinstance(record.get("output"), str):
        out["answer"] = clean(record["output"])
    return {**out, "targets": _targets(app, record, route)}


def _last_said(given: Any) -> tuple[str, int]:
    """The last text of the user, and how many other messages the request had."""
    if isinstance(given, str):
        return given, 0
    if isinstance(given, list):
        for m in reversed(given):
            if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
                return m["content"], len(given) - 1
    return "", 0


def _targets(app: Epigram, record: dict[str, Any], route: dict[str, Any]) -> list[dict[str, Any]]:
    """The suites that test the route or the prompt of the request, then the files that could start one."""
    from epigram.cli import cmd_prompts
    from epigram.conventions.prompts import PromptNotFound, parse_ref
    from epigram.errors import StartupError
    from epigram.evals.suite import SuiteError, discover_suites, parse_suite

    prompt, variables = (parse_ref(record.get("prompt")) or (None,))[0], []
    if prompt is not None:
        try:
            variables = list(cmd_prompts.registry(app.root).get(prompt).variables)
        except (PromptNotFound, StartupError):  # deleted since, or a broken file
            prompt = None
    names = discover_suites(app.root)
    by_route, by_prompt = [], []
    for name in names:
        try:
            s = parse_suite(app.root, name)
        except SuiteError:
            continue  # the Evals page shows it with its error
        if s.route == route["path"]:
            by_route.append(_target(name, False, route=s.route))
        elif prompt is not None and s.prompt == prompt:
            by_prompt.append(_target(name, False, prompt=prompt, variables=variables))
    new = [_target(_free_name(route["path"], names), True, route=route["path"])]
    if prompt is not None:
        new.append(_target(_free_name(prompt, [*names, new[0]["suite"]]), True, prompt=prompt, variables=variables))
    return by_route + by_prompt + new


def _target(suite: str, new: bool, *, route: str | None = None, prompt: str | None = None,
            variables: list[str] | None = None) -> dict[str, Any]:
    return {"suite": suite, "file": f"evals/{suite}.toml", "new": new, "route": route, "prompt": prompt, "variables": variables}


def _free_name(wanted: str, taken: list[str]) -> str:
    base = re.sub(r"[^a-z0-9_]+", "-", wanted.lower()).strip("-")[:56] or "suite"
    return next(n for n in (base, *(f"{base}-{i}" for i in range(2, len(taken) + 3))) if n not in taken)


# ------------------------------------------------------------------ the text


def build(app: Epigram, c: NewCase) -> dict[str, Any]:
    """`text`: what to paste, or to save as a new file. `problem`: why `epigram eval` would refuse it."""
    from epigram.evals.suite import SuiteError, suite_path

    try:
        path = suite_path(app.root, c.suite)
    except SuiteError as exc:
        raise HTTPError(422, "invalid_request", str(exc)) from None
    out: dict[str, Any] = {"file": f"evals/{c.suite}.toml", "new": not path.is_file(), "place": "new", "text": "", "problem": None}
    out["holds"] = [PII_NAMES.get(k, k) for k in sorted({s.kind for t in (c.input, *c.vars.values(), *(e.value for e in c.expect)) for s in pii.scan(_whole(t))})]
    try:
        case = _case(c)
        if out["new"]:
            out["text"] = _head(app, c) + "\n" + toml_case(case)
            _check(app, c, out["text"])
        else:
            _into(app, c, path, case, out)
    except SuiteError as exc:
        out["problem"] = str(exc)
    return out


def _case(c: NewCase) -> dict[str, Any]:
    from epigram.evals.suite import SuiteError

    case: dict[str, Any] = {"input": _whole(c.input)} if c.route is not None else {"vars": {k: _whole(v) for k, v in c.vars.items()}}
    case["expect"] = []
    for e in c.expect:
        value: Any = _whole(e.value)
        if e.scorer == "json_schema":
            try:
                value = json.loads(value, parse_constant=_no_constant)
                toml_value(value)
            except (ValueError, RecursionError) as exc:
                raise SuiteError(f"scorer 'json_schema': not a JSON Schema that TOML can hold ({exc})") from None
        case["expect"].append({"scorer": e.scorer, "value": value})
    return case


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _whole(text: str) -> str:
    """Without halves of surrogate pairs, which no file can hold."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _head(app: Epigram, c: NewCase) -> str:
    """The lines above the cases of a new suite. A scorer that asks a model needs one: the judge is the model that
    served the request, and the embedding model is one that another suite uses."""
    from epigram.evals.suite import SuiteError

    if (c.route is None) == (c.prompt is None):
        raise HTTPError(422, "invalid_request", "a new suite needs a route or a prompt")
    lines = [f"route = {toml_string(c.route)}"] if c.route is not None else [f"prompt = {toml_string(c.prompt or '')}"]
    used = {e.scorer for e in c.expect}
    known = c.model if c.model in app.config.models else None
    if c.prompt is not None:
        if known is None:
            raise SuiteError("a prompt suite needs a model of epigram.toml, and this request used none")
        lines.append(f"model = {toml_string(known)}")
    if "llm_judge" in used and known is not None:
        lines.append(f"judge_model = {toml_string(known)}")
    if "similarity" in used and (other := _similarity_model(app)) is not None:
        lines.append(f"similarity_model = {toml_string(other)}")
    return "\n".join(lines) + "\n"


def _similarity_model(app: Epigram) -> str | None:
    from epigram.evals.suite import SuiteError, discover_suites, parse_suite

    for name in discover_suites(app.root):
        try:
            if (found := parse_suite(app.root, name).similarity_model) is not None:
                return found
        except SuiteError:
            continue
    return None


def _into(app: Epigram, c: NewCase, path: Path, case: dict[str, Any], out: dict[str, Any]) -> None:
    """A case for a suite that exists: a table for the end of the file, or a line for its JSON-lines file."""
    import tomllib

    from epigram.evals.suite import SuiteError, parse_suite, parse_suite_text
    from epigram.evals.suite import _case as check_case

    suite = parse_suite(app.root, c.suite)
    if (suite.route, suite.prompt) != (c.route, c.prompt):
        raise SuiteError(f"{out['file']} tests something else now. Open this again")
    text = path.read_text(encoding="utf-8")
    cases = tomllib.loads(text)["cases"]
    if isinstance(cases, str):
        out.update(file=cases, place="line", text=json_line(case) + "\n")
        _fill_in(c)
        check_case(json.loads(out["text"]), len(suite.cases), suite.route is not None, suite.path)
        used = {e["scorer"] for e in case["expect"]}
        for scorer, key in (("llm_judge", "judge_model"), ("similarity", "similarity_model")):
            if scorer in used and getattr(suite, key) is None:
                raise SuiteError(f"scorer {scorer} needs {key} in evals/{c.suite}.toml")
        _check_vars(app, c)
        return
    out.update(place="end", text=toml_case(case))
    try:
        parse_suite_text(app.root, c.suite, text + "\n[[cases]]\n" + "expect = [{ scorer = \"exact\", value = \"\" }]\n" + ('input = "x"\n' if c.route else ""))
    except SuiteError:
        out["place"] = "list"
        raise SuiteError(f"{out['file']} has its cases in one list. Write them as [[cases]] tables first, or pick a new file") from None
    _check(app, c, text + "\n" + out["text"])


def _check(app: Epigram, c: NewCase, text: str) -> None:
    from epigram.evals.suite import parse_suite_text

    _fill_in(c)
    parse_suite_text(app.root, c.suite, text)
    _check_vars(app, c)


def _fill_in(c: NewCase) -> None:
    """What is still empty, in words for the form."""
    from epigram.evals.suite import SuiteError

    if c.route is not None and not c.input:
        raise SuiteError("Write the message that the case sends")
    if empty := [k for k, v in c.vars.items() if not v]:
        raise SuiteError(f"Fill in {', '.join(empty)}")
    if not c.expect:
        raise SuiteError("Add at least one check")
    if any(not e.value.strip() for e in c.expect if e.scorer != "exact"):
        raise SuiteError("Fill in what the answer must do")


def _check_vars(app: Epigram, c: NewCase) -> None:
    from epigram.cli import cmd_prompts
    from epigram.conventions.prompts import PromptNotFound
    from epigram.errors import StartupError
    from epigram.evals.suite import SuiteError

    if c.prompt is None:
        return
    try:
        prompt = cmd_prompts.registry(app.root).get(c.prompt)
    except (PromptNotFound, StartupError) as exc:
        raise SuiteError(str(exc)) from None
    if set(c.vars) != set(prompt.variables):
        raise SuiteError(f"the variables of {prompt.ref} are {', '.join(prompt.variables) or 'none'}")


# ------------------------------------------------------------------ TOML and JSON

_ESCAPES = {"\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r", '"': '\\"', "\\": "\\\\"}


def _hidden(c: str) -> bool:
    """A character that an editor would not show, or that would change how the rest of the line looks."""
    return unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co") and c not in "\u200c\u200d"


def _escape(text: str, plain: str = "") -> str:
    out = []
    for c in text:
        if c in plain:
            out.append(c)
        elif c in _ESCAPES:
            out.append(_ESCAPES[c])
        elif _hidden(c):
            out.append(f"\\u{ord(c):04x}" if ord(c) < 0x10000 else f"\\U{ord(c):08x}")
        else:
            out.append(c)
    return "".join(out)


def toml_string(text: str) -> str:
    """A basic string. One with several lines keeps them, so that a person can read and edit it."""
    if "\n" not in text:
        return f'"{_escape(text)}"'
    body = _escape(text, plain='\n\t"')
    # three quotes would end the string, and so would one before its end
    body = re.sub(r'"{3,}|"+\Z', lambda m: '\\"' * len(m[0]), body)
    return f'"""\n{body}"""'


def _toml_key(key: str) -> str:
    return key if BARE_KEY.fullmatch(key) else f'"{_escape(key)}"'


def toml_value(value: Any) -> str:
    """A JSON value as TOML on one line. Raises ValueError for null, which TOML does not have."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return toml_string(value) if "\n" not in value else f'"{_escape(value)}"'
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(map(toml_value, value)) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {toml_value(v)}" for k, v in value.items()) + " }" if value else "{}"
    raise ValueError("TOML has no null")


def toml_case(case: dict[str, Any]) -> str:
    lines = ["[[cases]]"]
    if "input" in case:
        lines.append(f"input = {toml_string(case['input'])}")
    elif case["vars"]:
        lines.append("vars = { " + ", ".join(f"{_toml_key(k)} = {toml_string(v)}" for k, v in case["vars"].items()) + " }")
    checks = [f'{{ scorer = {toml_string(e["scorer"])}, value = {toml_string(e["value"]) if isinstance(e["value"], str) else toml_value(e["value"])} }}' for e in case["expect"]]
    lines.append("expect = [" + "".join(f"\n  {c}," for c in checks) + ("\n" if checks else "") + "]")
    return "\n".join(lines) + "\n"


def json_line(case: dict[str, Any]) -> str:
    """One line of a JSON-lines file. Every character that some reader takes for the end of a line is escaped."""
    text = json.dumps(case, ensure_ascii=False)
    return "".join(json.dumps(c)[1:-1] if _hidden(c) else c for c in text)
