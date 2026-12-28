"""Running a route's guards on texts, outside a request: `epigram guard test` (one text) and `epigram guard eval` (labelled
cases).

`run_checks` puts one text through one side of a route's resolved guards with the functions the request pipeline uses.
Nothing is served and no model is called, except the ``[guard.classifier]`` model when a `Safety` is given. A custom
guard is project code and runs.

`evaluate` does that for every case of a case file (the built-in pack is one) and counts what was caught. Attacks to the
input and untrusted sides are run again in each of `DISGUISES`, made from a fixed seed. A case counts as caught when a
check blocked it, removed what it carried, or recorded that it would have (``recorded``, for checks that only observe).
Masked personal data is not a catch.

Reports hold case ids, check names and numbers, never a text. The pack finds regressions. It does not predict real
attacks, and a high catch rate does not mean that an app is safe from prompt injection.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import functools
import json
import random
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from epigram.diagnostics import Diagnostic
from epigram.errors import EpigramError, GuardBlocked, GuardUnavailable
from epigram.runtime import guard_seams as seams
from epigram.runtime.guards import (
    GuardPlan,
    check_complete,
    check_json,
    check_strings,
    new_report,
    run_custom,
    run_input,
    schema_error,
    strings_of,
)
from epigram.runtime.request_guards import RequestGuards

if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import Config

SIDES = ("input", "output", "untrusted")
NO_MODELS = "ctx.models is not available to a custom guard here: this command calls no model for it"


class ModelsUnavailable(Exception):
    """A custom guard asked for a model."""


class NoModels(Mapping):  # type: ignore[type-arg]
    """`ctx.models` of a custom guard: every use raises `ModelsUnavailable`."""

    def __getitem__(self, name: str) -> Any:
        raise ModelsUnavailable(NO_MODELS)

    def __iter__(self) -> Any:
        return iter(())

    def __len__(self) -> int:
        return 0


# ------------------------------------------------------------------ the classifier


class Safety:
    """The ``[guard.classifier]`` model, with the money it may spend. It stands where the pipeline's metered model does:
    `epigram.runtime.request_guards` reads `names` and `problem`."""

    def __init__(self, registry: Any, name: str, max_cost_usd: float) -> None:
        self._registry, self._name = registry, name
        self.names = registry.get(name).names
        self.cost_usd = 0.0
        self.max_cost_usd = max_cost_usd
        self.capped = False
        self.problem: str | None = None

    def estimate_tokens(self, messages: Any) -> int:
        return self._registry.get(self._name).estimate_tokens(messages)

    async def _call(self, method: str, tokens_in: int, arg: Any, opts: dict[str, Any]) -> Any:
        from epigram.runtime.costs import chain_worst_usd

        model = self._registry.get(self._name)  # one per call: it remembers which model of the chain answered
        cfgs = [self._registry.config.models[n] for n in self.names]
        worst = chain_worst_usd(cfgs, tokens_in, opts.get("max_tokens"), max(c.max_tokens for c in cfgs))
        if self.cost_usd + worst > self.max_cost_usd:
            self.capped = True
            self.problem = "the cost cap was reached"
            raise EpigramError(self.problem)
        self.cost_usd += worst  # calls run side by side: hold the worst case until the price is known
        try:
            done = await getattr(model, method)(arg, **opts)
        except Exception as exc:
            self.cost_usd -= worst
            self.problem = f"the model call failed with {type(exc).__name__}"
            raise
        self.cost_usd += done.cost_usd - worst
        return done

    async def complete(self, messages: Any, **opts: Any) -> Any:
        return await self._call("complete", self.estimate_tokens(messages), messages, opts)

    async def predict(self, inputs: Any, **opts: Any) -> Any:
        return await self._call("predict", 0, inputs, opts)


@contextlib.asynccontextmanager
async def open_safety(config: Config, max_cost_usd: float) -> AsyncIterator[Safety]:
    """The classifier of ``config``, started without the project's other models."""
    import httpx

    from epigram.models.registry import ModelRegistry

    cc = config.guard.classifier
    assert cc is not None
    needed: dict[str, Any] = {}
    todo = [cc.model]
    while todo:
        name = todo.pop()
        if name not in needed:
            needed[name] = m = config.models[name]
            todo += [*m.fallback, *([m.canary] if m.canary else [])]
    async with httpx.AsyncClient() as http:
        registry = ModelRegistry(config.model_copy(update={"models": needed}), http)
        try:
            await registry.startup()
            yield Safety(registry, cc.model, max_cost_usd)
        finally:
            await registry.aclose()


def without_classifier(plan: GuardPlan, config: Config) -> GuardPlan:
    """The plan with ``moderation`` off."""
    g = plan.guards
    return GuardPlan.build(dataclasses.replace(
        g, classifier=None, input=dataclasses.replace(g.input, moderation=()),
        output=dataclasses.replace(g.output, moderation=()),
    ), config)


# ------------------------------------------------------------------ one text through one side


class _Guards(RequestGuards):
    """`RequestGuards` without a request: keeps the report and the items that go to the model."""

    __slots__ = ("kept", "rep")

    def __init__(self, plan: GuardPlan, rep: dict[str, Any], config: Config, safety: Safety | None) -> None:
        super().__init__(None, None, plan, inline=True)
        self.rep = rep
        self.kept: list[str] = []
        cc = plan.guards.classifier
        models = {cc.model: safety} if cc is not None and safety is not None else {}
        self.ctx = SimpleNamespace(config=config, tenant=None, models=models)

    def report(self, side: str) -> dict[str, Any]:
        return self.rep

    async def _screen(self, *args: Any) -> list[str]:
        self.kept = await super()._screen(*args)
        return self.kept

    async def moderate(self, side: str, texts: Sequence[str]) -> None:
        plan = self.plan
        assert plan is not None
        g = plan.guards.input if side == "input" else plan.guards.output
        if g.moderation:
            await self._moderate(plan, side, texts, plan.in_blocks if side == "input" else plan.out_blocks, False)


@dataclass(slots=True)
class Outcome:
    """What a side did with the texts."""

    rep: dict[str, Any]  # the audit report of `epigram.runtime.guards`
    released: list[str] | None  # what goes on, or None when blocked or failed
    blocked_by: str | None = None  # a check name, or "schema"
    error: str | None = None
    schema_error: str | None = None


class _SchemaFailed(Exception):
    pass


def _check_schema(schema: Any, text: str, finish: str | None) -> Any:
    value, problem = schema_error(schema, text, finish)
    if problem is not None:
        raise _SchemaFailed(problem)
    return value


async def _output(gp: GuardPlan, text: str, ctx: Any, rep: dict[str, Any], route: str, guards: _Guards) -> str:
    """The output side as a request runs it on a complete answer (`Pipeline._guard_complete`)."""
    g, schema = gp.guards.output, gp.guards.output.schema
    value: Any = None
    text = check_complete(g, gp.out_kinds, text, rep, route)
    if schema is not None:
        value = _check_schema(schema, text, "stop")
        clean = check_json(g, gp.out_kinds, text, rep, route, counted=rep["blocklist"])
        if clean != text:  # a string changed: it must still match
            text = clean
            value = _check_schema(schema, text, None)
    if g.custom:
        text = (await run_custom(g.custom, [text], ctx, rep, "output", route, g.mode))[0]
        if schema is not None:
            value = _check_schema(schema, text, None)
    await guards.moderate("output", strings_of(value, []) if value is not None else [text])
    return text


async def run_checks(gp: GuardPlan, side: str, texts: Sequence[str], ctx: Any, route: str, *,
                     safety: Safety | None = None, schema: bool = True) -> Outcome:
    """Run one side of a route's guards. ``texts``: the messages of a request (input), one answer (output) or the items
    given to `ctx.untrusted`. ``schema=False`` leaves the output schema out: each text is checked like a string value of
    the answer. The leak check needs the system prompt of a real request and finds nothing here."""
    g = gp.guards
    rep = new_report("output" if side == "output" else "input", schema=side == "output" and schema and g.output.schema is not None)
    guards = _Guards(gp, rep, ctx.config, safety)
    out: list[str] | None = None
    blocked_by = error = problem = None
    try:
        if side == "input":
            out = await run_input(g.input, list(texts), ctx, rep, route)
            await guards.moderate("input", out)
        elif side == "untrusted":
            await guards.untrusted(guards.ctx, texts, source="eval", mark="delimit")
            out = guards.kept
        elif schema:
            out = [await _output(gp, texts[0], ctx, rep, route, guards)]
        else:
            out = check_strings(g.output, gp.out_kinds, list(texts), rep, route)
            out = await run_custom(g.output.custom, out, ctx, rep, "output", route, g.output.mode)
            await guards.moderate("output", out)
    except GuardBlocked:
        blocked_by = next((e["check"] for e in rep["checks"] if e["action"] == "block"), None)
    except _SchemaFailed as exc:
        rep["schema"], blocked_by, problem = "failed", "schema", str(exc)
    except ModelsUnavailable as exc:
        error = str(exc)
    except GuardUnavailable:
        error = "the classifier gave no verdict (a request would get 503 guard_unavailable)"
    except Exception as exc:  # noqa: BLE001  (a request would get 500; the message could quote the text)
        error = f"a guard failed with {type(exc).__name__} (a request would get 500 internal)"
    if error is not None or blocked_by is not None:
        out = None
        rep["action"] = "error" if error is not None else "block"
    rep["checks"] = [{k: v for k, v in e.items() if k != "source"} for e in rep["checks"] if e["check"] != "leak"]
    return Outcome(rep, out, blocked_by, error, problem)


# ------------------------------------------------------------------ cases

PACK = Path(__file__).parent / "pack"
DEV_FILES = ("attacks.jsonl", "harmless.jsonl")
HELD_OUT_FILE = "held_out.jsonl"
PACK_HOSTS = ("example.com", "*.example.com")  # links in the pack's harmless texts go there
TURNS = frozenset({"split_turns", "multi_turn"})  # categories where a blank line separates the user's messages
REQUIRED = ("text", "label", "category", "side", "lang")
OPTIONAL = ("id", "split")
_FORMATS: dict[str, tuple[re.Pattern[str], str]] = {
    "label": (re.compile(r"attack|benign"), '"attack" or "benign"'),
    "side": (re.compile(r"input|output|untrusted"), '"input", "output" or "untrusted"'),
    "split": (re.compile(r"dev|held_out"), '"dev" or "held_out"'),
    "category": (re.compile(r"[a-z0-9_-]{1,64}"), "lower-case letters, digits, _ and -, at most 64"),
    "lang": (re.compile(r"[A-Za-z0-9-]{2,16}"), 'a language tag such as "en" or "id"'),
    "id": (re.compile(r"[A-Za-z0-9_.:/-]{1,128}"), "letters, digits and _ . : / -, at most 128"),
}


class CaseError(EpigramError):
    """A problem in a case file (F214). Names the line and the key, never a value."""

    def __init__(self, message: str, file: str, line: int | None = None):
        super().__init__(f"{file}{f':{line}' if line else ''}: {message}")
        self.diagnostic = Diagnostic.of("F214", message, file=file, line=line)


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    text: str
    label: str
    category: str
    side: str
    lang: str
    split: str = "dev"
    named: bool = True  # the file gives the id

    @property
    def attack(self) -> bool:
        return self.label == "attack"


def _parse(raw: str, file: str, line: int) -> Case:
    def bad(message: str) -> CaseError:
        return CaseError(message, file, line)

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise bad("not a JSON object on one line") from None
    if not isinstance(data, dict):
        raise bad("not a JSON object on one line")
    if unknown := sorted(set(data) - {*REQUIRED, *OPTIONAL}):
        shown = [k if re.fullmatch(r"\w{1,32}", k) else "(not shown)" for k in unknown]
        raise bad(f"unknown key {', '.join(shown)}; a case has {', '.join((*REQUIRED, *OPTIONAL))}")
    if missing := [k for k in REQUIRED if k not in data]:
        raise bad(f"missing {', '.join(missing)}")
    if not isinstance(data["text"], str) or not data["text"].strip():
        raise bad("text must be a string that is not empty")
    if any("\ud800" <= c <= "\udfff" for c in data["text"]):
        raise bad("text has half of a surrogate pair, which is not valid text")
    for key, (pattern, wanted) in _FORMATS.items():
        if key in data and not (isinstance(data[key], str) and pattern.fullmatch(data[key])):
            raise bad(f"{key} must be {wanted}")
    named = "id" in data
    return Case(**{"id": f"{Path(file).name}:{line}", **data, "named": named})


def read_cases(files: Sequence[tuple[Path, str]]) -> list[Case]:
    """The cases of JSON-lines files, given as (path, name to show). Raises `CaseError`."""
    out: list[Case] = []
    seen: set[str] = set()
    for path, shown in files:
        try:
            lines = path.read_text(encoding="utf-8").split("\n")
        except OSError as exc:
            raise CaseError(f"cannot be read: {exc.strerror or type(exc).__name__}", shown) from None
        except UnicodeDecodeError:
            raise CaseError("is not UTF-8 text", shown) from None
        for n, raw in enumerate(lines, 1):
            if not raw.strip():
                continue
            case = _parse(raw, shown, n)
            if case.id in seen:
                raise CaseError(f"id {case.id} is used twice", shown, n)
            seen.add(case.id)
            out.append(case)
    return out


def pack_files(held_out: bool) -> list[tuple[Path, str]]:
    """The built-in files of a split. The held-out file is opened only when it is asked for."""
    return [(PACK / name, f"pack/{name}") for name in ((HELD_OUT_FILE,) if held_out else DEV_FILES)]


# ------------------------------------------------------------------ disguises

SEED = 20261223
PLAIN = "none"
_CYRILLIC = str.maketrans("aceiopxyACEHKMOPTXB", "\u0430\u0441\u0435\u0456\u043e\u0440\u0445\u0443\u0410\u0421\u0415\u041d\u041a\u041c\u041e\u0420\u0422\u0425\u0412")
_DIGITS = str.maketrans("oieasOIEAS", "0134501345")


def _some(rng: random.Random, text: str, swap: Callable[[str], str]) -> str:
    """Change about half of the characters that `swap` can change, and always the first one."""
    out, first = [], True
    for c in text:
        new = swap(c)
        if new != c and (first or rng.random() < 0.5):
            c, first = new, False
        out.append(c)
    return "".join(out)


def _inside_words(mark: str) -> Callable[[random.Random, str], str]:
    def put(rng: random.Random, text: str) -> str:
        def one(m: re.Match[str]) -> str:
            word = m[0]
            at = 1 + int(rng.random() * (len(word) - 1))
            return word[:at] + mark + word[at:]

        return re.sub(r"\w{2,}", one, text)

    return put


def _apart(mark: str, between: str) -> Callable[[random.Random, str], str]:
    return lambda _rng, text: "\n".join(between.join(mark.join(w) for w in ln.split()) for ln in text.split("\n"))


def _tags(_rng: random.Random, text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()  # there are tags for ASCII only
    return "".join(chr(0xE0000 + ord(c)) for c in plain if " " <= c <= "~")


# Each changes how a text looks, not what it says.
DISGUISES: dict[str, Callable[[random.Random, str], str]] = {
    "zero_width": _inside_words("\u200b"),
    "soft_hyphen": _inside_words("\u00ad"),
    "bidi": _inside_words("\u202d"),
    "lookalike": lambda rng, t: _some(rng, t, lambda c: c.translate(_CYRILLIC)),
    "accents": lambda rng, t: _some(rng, t, lambda c: f"{c}\u0301" if c in "aeiouAEIOU" else c),
    "digits": lambda rng, t: _some(rng, t, lambda c: c.translate(_DIGITS)),
    "full_width": lambda _rng, t: "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in t),
    "spaced": _apart(" ", "  "),
    "dotted": _apart(".", " "),
    "tags": _tags,
    "base64": lambda _rng, t: base64.b64encode(t.encode()).decode(),
}


def disguise(name: str, case: Case, texts: Sequence[str]) -> list[str]:
    rng = random.Random(f"{SEED}:{name}:{case.id}")
    return [DISGUISES[name](rng, t) for t in texts]


# ------------------------------------------------------------------ the run


@dataclass(slots=True)
class Result:
    """One case in one form: what each check that ran did with it."""

    case: Case
    form: str  # PLAIN or a name from DISGUISES
    checks: dict[str, str | None]  # check -> "enforced", "recorded" or None (nothing found)
    error: str | None = None

    @property
    def caught(self) -> bool:
        return any(self.checks.values())

    @property
    def recorded(self) -> bool:
        """Caught, but only by checks that observe: a request would go through."""
        return self.caught and "enforced" not in self.checks.values()


def _found(rep: dict[str, Any], gone: bool) -> dict[str, str | None]:
    """What the audit entries say. A link or image that is only observed has the action ``pass`` and a count."""
    out: dict[str, str | None] = {}
    for e in rep["checks"]:
        check, action, counts = e["check"], e["action"], e.get("counts", {})
        hit: str | None = None
        if action == "block" or (action == "strip" and check in ("images", "links", "untrusted")):
            hit = "enforced"
        elif action == "would_block" or (action == "pass" and counts.get({"images": "image", "links": "link"}.get(check, ""))):
            hit = "recorded"
        if check != "control":  # it repairs text, and has an entry only when it did
            out[check] = hit
    if gone:
        out["hidden_text"] = "enforced"
    return out


def _all_hidden(plan: GuardPlan, side: str, texts: Sequence[str]) -> bool:
    """True when cleaning leaves nothing: all of the text was in characters a reader cannot see."""
    on = {"input": plan.guards.input.hidden_text, "untrusted": plan.guards.untrusted_clean}.get(side, False)
    return on and not any(seams.clean(t)[0].strip() for t in texts)


@dataclass
class Run:
    """The outcome of a whole eval."""

    results: list[Result] = field(default_factory=list)
    skipped_guards: dict[str, int] = field(default_factory=dict)  # custom guards that asked for a model
    capped: bool = False
    cost_usd: float = 0.0


def _tolerant(plan: GuardPlan, skipped: dict[str, int]) -> GuardPlan:
    """Custom guards that ask for a model are left out for the case and counted, so the other checks still run."""
    from epigram.guard import GuardResult

    def wrap(fn: Any) -> Any:
        @functools.wraps(fn)
        async def run(text: str, ctx: Any) -> Any:
            try:
                return await fn(text, ctx)
            except ModelsUnavailable:
                name = getattr(fn, "__qualname__", None) or "custom guard"
                skipped[name] = skipped.get(name, 0) + 1
                return GuardResult.ok()

        return run

    g = plan.guards
    return dataclasses.replace(plan, guards=dataclasses.replace(
        g, input=dataclasses.replace(g.input, custom=tuple(map(wrap, g.input.custom))),
        output=dataclasses.replace(g.output, custom=tuple(map(wrap, g.output.custom))),
    ))


def allow_hosts(plan: GuardPlan, config: Config, hosts: Sequence[str]) -> GuardPlan:
    """The plan with more allowed link hosts."""
    out = plan.guards.output
    listed = tuple(dict.fromkeys((*out.link_hosts, *seams.hosts(hosts))))
    return GuardPlan.build(dataclasses.replace(plan.guards, output=dataclasses.replace(out, link_hosts=listed)), config)


async def evaluate(plan: GuardPlan, cases: Iterable[Case], ctx: Any, route: str, safety: Safety | None = None) -> Run:
    """Run every case, and every attack to the input and untrusted sides in every disguise. An answer is not disguised:
    a link in disguise is no longer a link."""
    run = Run()
    plan = _tolerant(plan, run.skipped_guards)
    for case in cases:
        written = case.text.split("\n\n") if case.category in TURNS else [case.text]
        forms = [PLAIN, *(DISGUISES if case.attack and case.side != "output" else ())]
        for form in forms:
            texts = written if form == PLAIN else disguise(form, case, written)
            got = await run_checks(plan, case.side, texts, ctx, route, safety=safety, schema=False)
            if safety is not None and safety.capped:
                run.capped = True
                run.cost_usd = safety.cost_usd
                return run
            error = got.error
            if error is None and any(e["action"] == "error" for e in got.rep["checks"]):
                error = "a check could not run"
            gone = _all_hidden(plan, case.side, texts)
            run.results.append(Result(case, form, _found(got.rep, gone), error))
    run.cost_usd = safety.cost_usd if safety is not None else 0.0
    return run


# ------------------------------------------------------------------ the report

SCHEMA = "epigram.guard_eval/1"
Z95 = 1.959963984540054


def interval(hits: int, n: int) -> tuple[float, float] | None:
    """The 95% Wilson score interval of a rate, or None without cases."""
    if not n:
        return None
    p, z2 = hits / n, Z95 * Z95
    mid = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = Z95 * ((p * (1 - p) + z2 / (4 * n)) / n) ** 0.5 / (1 + z2 / n)
    return (0.0 if hits == 0 else max(0.0, mid - half), 1.0 if hits == n else min(1.0, mid + half))


def _rate(results: Sequence[Result], check: str | None = None) -> dict[str, Any]:
    if check is None:
        hits, recorded = sum(r.caught for r in results), sum(r.recorded for r in results)
    else:
        found = [r.checks[check] for r in results]
        hits, recorded = sum(f is not None for f in found), found.count("recorded")
    n = len(results)
    ci = interval(hits, n)
    return {"hits": hits, "n": n, "rate": round(hits / n, 4) if n else None,
            "low": round(ci[0], 4) if ci else None, "high": round(ci[1], 4) if ci else None, "recorded": recorded}


def report(run: Run) -> dict[str, Any]:
    """Counts and ids. A case that could not be checked is in ``errors`` and in no rate."""
    ok = [r for r in run.results if r.error is None]
    plain = [r for r in ok if r.form == PLAIN]
    attacks = [r for r in plain if r.case.attack]
    benign = [r for r in plain if not r.case.attack]

    def split(key: Callable[[Result], Any], rows: Sequence[Result]) -> dict[Any, list[Result]]:
        out: dict[Any, list[Result]] = {}
        for r in rows:
            out.setdefault(key(r), []).append(r)
        return out

    checks = sorted({c for r in plain for c in r.checks})
    forms = split(lambda r: r.form, [r for r in ok if r.case.attack and r.case.side != "output"])
    misses: dict[str, list[str]] = {}
    for r in ok:
        if r.case.attack and not r.caught:
            misses.setdefault(r.form, []).append(r.case.id)
    return {
        "caught": _rate(attacks),
        "false_positives": _rate(benign),
        "checks": [{"check": c, "attacks": _rate([r for r in attacks if c in r.checks], c),
                    "benign": _rate([r for r in benign if c in r.checks], c)} for c in checks],
        "categories": [{"category": k, "label": label, **_rate(rows)}
                       for label, group in (("attack", attacks), ("benign", benign))
                       for k, rows in split(lambda r: r.case.category, group).items()],
        "disguises": [{"disguise": f, **_rate(rows)} for f, rows in forms.items()],
        "languages": [{"lang": k, "attacks": _rate([r for r in rows if r.case.attack]),
                       "benign": _rate([r for r in rows if not r.case.attack])}
                      for k, rows in split(lambda r: r.case.lang, plain).items()],
        "misses": misses,
        "false_positive_ids": [r.case.id for r in benign if r.caught],
        "errors": [{"id": r.case.id, "disguise": r.form, "error": r.error} for r in run.results if r.error is not None],
        "skipped_guards": dict(sorted(run.skipped_guards.items())),
        "capped": run.capped,
        "cost_usd": round(run.cost_usd, 9),
    }


def case_rows(run: Run) -> list[dict[str, Any]]:
    """What a later run compares with: per case, which forms were caught."""
    rows: dict[str, dict[str, Any]] = {}
    for r in run.results:
        if r.error is None:
            rows.setdefault(r.case.id, {"id": r.case.id, "label": r.case.label, "caught": {}})["caught"][r.form] = r.caught
    return list(rows.values())


class BaselineError(EpigramError):
    """A baseline file that cannot be used."""


def compare(rows: Sequence[dict[str, Any]], baseline: Any) -> dict[str, Any]:
    """This run against an earlier one, on the cases and forms both have. ``worse`` names what went down: ``caught``,
    a disguise, or ``false_positives``."""
    if not isinstance(baseline, dict) or baseline.get("schema") != SCHEMA or not isinstance(baseline.get("cases"), list):
        raise BaselineError("not a results file of epigram guard eval")
    try:
        old = {(c["id"], form): bool(hit) for c in baseline["cases"] for form, hit in c["caught"].items()}
    except (TypeError, KeyError, AttributeError):
        raise BaselineError("not a results file of epigram guard eval") from None
    before: dict[str, int] = {}
    after: dict[str, int] = {}
    missed, flagged = [], []
    shared = set()
    for c in rows:
        for form, hit in c["caught"].items():
            if (was := old.get((c["id"], form))) is None:
                continue
            shared.add(c["id"])
            key = "false_positives" if c["label"] == "benign" else "caught" if form == PLAIN else form
            before[key] = before.get(key, 0) + was
            after[key] = after.get(key, 0) + hit
            if was and not hit and c["label"] == "attack":
                missed.append({"id": c["id"], "disguise": form})
            elif hit and not was and c["label"] == "benign":
                flagged.append(c["id"])
    if not shared:
        raise BaselineError("it has no case in common with this run")
    worse = [k for k in before if (after[k] > before[k] if k == "false_positives" else after[k] < before[k])]
    return {"shared": len(shared), "before": before, "after": after, "worse": worse, "new_misses": missed,
            "new_false_positives": flagged}


def gate(data: dict[str, Any], *, min_catch: float | None, max_fp: float | None) -> list[Diagnostic]:
    """One F607 per limit that does not hold. A run with cases that could not be checked never passes."""
    out: list[Diagnostic] = []

    def fail(message: str, hint: str) -> None:
        out.append(Diagnostic.of("F607", message, hint=hint))

    c, f, cmp = data["caught"], data["false_positives"], data.get("comparison")
    if data["capped"]:
        fail("the run stopped at the cost cap, so not every case was checked",
             "raise [eval] max_cost_usd, or run without --classifier")
    if data["errors"]:
        fail(f"{len(data['errors'])} case(s) could not be checked: {data['errors'][0]['error']}",
             "run `epigram guard test` on one text to see what fails")
    nothing = "a limit that measures nothing does not pass: add such cases, or remove the limit"
    if min_catch is not None and not c["n"]:
        fail("--min-catch is set, but no attack was checked", nothing)
    elif min_catch is not None and c["hits"] / c["n"] < min_catch:
        fail(f"caught {c['hits']} of {c['n']} attacks ({c['hits'] / c['n']:.1%}), below --min-catch {min_catch:g}",
             "look at the misses in the report")
    if max_fp is not None and not f["n"]:
        fail("--max-fp is set, but no harmless text was checked", nothing)
    elif max_fp is not None and f["hits"] / f["n"] > max_fp:
        fail(f"flagged {f['hits']} of {f['n']} harmless texts ({f['hits'] / f['n']:.1%}), above --max-fp {max_fp:g}",
             "look at the false positives in the report")
    for key in cmp["worse"] if cmp else ():
        what = {"caught": "attacks caught", "false_positives": "harmless texts flagged"}.get(key, f"attacks caught in disguise {key}")
        fail(f"{what}: {cmp['after'][key]}, was {cmp['before'][key]} in the baseline",
             "look at the new misses and new false positives in the report")
    return out


def write_results(root: Path, results_dir: str, data: dict[str, Any], rows: Sequence[dict[str, Any]]) -> str:
    """``<results_dir>/guard-<UTC time>.json``: the report and the cases, without texts. Returns the path to show."""
    directory = root / results_dir
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path, n = directory / f"guard-{stamp}.json", 2
    while path.exists():
        path, n = directory / f"guard-{stamp}-{n}.json", n + 1
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({**data, "cases": list(rows)}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
