"""The stages of `epigram check`.

Each stage is ``(index) -> list[Diagnostic]``. Heavy imports stay inside the stage functions so the default check
stays fast. Stage order and which stages run by default live in ``epigram.check.engine``.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import difflib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

from epigram.check.index import ProjectIndex, SourceFile, dotted, import_aliases, walk
from epigram.diagnostics import CODES, Diagnostic

AI_DECORATORS = ("chat", "generate", "embed")


class Skipped(Exception):
    """Raised by a stage that cannot run (for example no type checker installed): the stage is `skipped`, and the
    diagnostics carried here are still reported."""

    def __init__(self, diagnostics: list[Diagnostic]):
        super().__init__("skipped")
        self.diagnostics = diagnostics


def _did_you_mean(word: str, choices: Iterable[str]) -> str | None:
    close = difflib.get_close_matches(word, list(choices), n=1, cutoff=0.6)
    return f"did you mean {close[0]!r}?" if close else None


# -- config (F1xx) ---------------------------------------------------------------------------------------------
def config_stage(index: ProjectIndex) -> list[Diagnostic]:
    from epigram.config import _config_diagnostics

    config, diags = _config_diagnostics(index.root, index.profile)
    index.config = config
    if config is not None:
        # F806 is reported by the policy stage (with its epigram.toml line). With an invalid config the policy stage
        # has nothing to work on, so it stays here then.
        index.extra["weakened"] = [d for d in diags if d.code == "F806"]
        diags = [_guard_line(d, index) for d in diags if d.code != "F806"]
    return diags


def _guard_line(d: Diagnostic, index: ProjectIndex) -> Diagnostic:
    """The diagnostic with its epigram.toml line, when it names a ``[guard]`` key. (The config loader knows no lines.)"""
    from epigram.ledger import guard_key_line

    m = re.match(r"guard\.([a-z_]+(?:\.[a-z_]+)?)", d.message)
    if d.line is not None or m is None or index.config is None:
        return d
    key = "classifier.model" if m[1] == "classifier" else m[1]
    return dataclasses.replace(d, line=guard_key_line(index, key, index.config.profile))


# -- discovery (F2xx, F3xx) ------------------------------------------------------------------------------------
def discovery_stage(index: ProjectIndex) -> list[Diagnostic]:
    """Discover routes, services and tools and plan every handler and service, as startup does, without starting the
    app, opening storage or loading a model (the approach of `epigram routes`)."""
    from epigram.app import is_builtin_path, path_params
    from epigram.config import Config
    from epigram.conventions.di import Container
    from epigram.conventions.discovery import discover
    from epigram.conventions.tools import collect_tools
    from epigram.errors import StartupError

    def coded(exc: StartupError) -> Diagnostic:
        # A startup problem without its own code is about importing the project (for example another module
        # named `app` shadows it), so it is reported as an import error.
        return exc.diagnostic or Diagnostic.of("F201", str(exc))

    # F208: python model entries, checked statically (no project code is imported for them).
    from epigram.conventions.ml import check_entries

    ml = check_entries(index.root, index.config.models) if index.config is not None else []
    # Route modules run user code at import: anything they print must not reach stdout (the --json envelope).
    with contextlib.redirect_stdout(sys.stderr):
        try:
            manifest = discover(index.root)
        except StartupError as exc:
            return [*ml, coded(exc)]
        container = Container(index.config or Config(root=index.root))
        out: list[Diagnostic] = list(ml)
        for svc in manifest.services:
            try:
                container.register(svc)
            except StartupError as exc:
                out.append(coded(exc))
        for svc in manifest.services:
            try:
                container._service_plan(svc)  # cycles and scope errors, also for services no handler uses
            except StartupError as exc:
                out.append(coded(exc))
        for spec in manifest.routes:
            if is_builtin_path(spec.path):
                rel = _rel(index, str(spec.file))
                out.append(Diagnostic.of("F204", f"{rel}: route {spec.path} is reserved for a built-in endpoint",
                                         file=rel, hint="rename the route file or its folder"))
            try:
                container.plan_handler(spec.handler, path_params(spec.path), spec.file)
            except StartupError as exc:
                out.append(coded(exc))
        out += [coded(exc) for exc in collect_tools(index.root, container)[1]]
    index.extra["routes"] = manifest.routes
    return out


# -- api (F4xx) ------------------------------------------------------------------------------------------------
def _manifest() -> dict:
    from epigram import api_manifest

    return api_manifest.load()["symbols"]


def _epigram_submodules() -> set[str]:
    import epigram

    names: set[str] = set()
    for base in epigram.__path__:
        for p in Path(base).iterdir():
            if p.name.startswith("_") and p.name != "__init__.py":
                continue
            if p.suffix == ".py":
                names.add(p.stem)
            elif p.is_dir() and (p / "__init__.py").exists():
                names.add(p.name)
    names.discard("__init__")
    return names


def _api_file(f: SourceFile, tree: ast.Module, symbols: dict, submodules: set[str], index: ProjectIndex,
              out: list[Diagnostic]) -> None:
    public = {s for s in symbols if "." not in s}  # submodule entries ("pii.scan") are not `epigram` attributes

    def f401(name: str, line: int) -> None:
        close = difflib.get_close_matches(name, sorted(public), n=3, cutoff=0.6)
        hint = (f"did you mean {', '.join(repr(c) for c in close)}?" if close
                else "run `epigram api` to list every public name.")
        out.append(Diagnostic.of("F401", f"epigram has no public name {name!r}", file=f.rel, line=line, hint=hint))

    epigram_aliases: set[str] = set()  # local names bound to the epigram package itself
    for node in walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "epigram" and not node.level:
            for a in node.names:
                if a.name != "*" and a.name not in public and a.name not in submodules:
                    f401(a.name, node.lineno)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "epigram" or (a.name.startswith("epigram.") and not a.asname):
                    epigram_aliases.add(a.asname or "epigram")
    if epigram_aliases:
        for node in walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id in epigram_aliases and node.attr not in public
                    and node.attr not in submodules and not node.attr.startswith("__")):
                f401(node.attr, node.lineno)

    aliases = import_aliases(tree)
    models = index.config.models if index.config is not None else None
    for node in walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for deco in node.decorator_list:
            if not isinstance(deco, ast.Call):
                continue
            name = dotted(deco.func, aliases)
            if name is None or not name.startswith("epigram."):
                continue
            short = name[len("epigram."):]
            entry = symbols.get(short)
            if entry is None or entry.get("kind") != "decorator":
                continue
            options = [o["name"] for o in entry.get("options", [])]
            for kw in deco.keywords:
                if kw.arg is not None and kw.arg not in options:
                    hint = _did_you_mean(kw.arg, options) or f"@{short} accepts: {', '.join(options)}"
                    out.append(Diagnostic.of(
                        "F402", f"@{short} has no option {kw.arg!r}", file=f.rel, line=kw.value.lineno, hint=hint,
                    ))
            if short not in (*AI_DECORATORS, "predict") or models is None:
                continue
            model_node = _model_arg(deco, positional=short == "predict")
            if model_node is None:
                continue
            model = model_node.value
            line = model_node.lineno
            if model not in models:
                hint = _did_you_mean(model, models) or (
                    f"defined models: {', '.join(sorted(models))}" if models else "add [models.<name>] to epigram.toml"
                )
                out.append(Diagnostic.of(
                    "F403", f"@{short} uses model {model!r}, which epigram.toml does not define", file=f.rel, line=line,
                    hint=hint,
                ))
            elif short == "predict" and is_llm(index.config, model):
                out.append(Diagnostic.of(
                    "F404", f"@predict uses model {model!r}, which is a language model", file=f.rel, line=line,
                    hint="point @predict at an onnx, python or protocol = \"http\" model, or use @chat, @generate or "
                         "@embed for language models",
                ))
            elif short == "predict":
                continue
            elif not is_llm(index.config, model):
                out.append(Diagnostic.of(
                    "F404", f"@{short} uses model {model!r}, which is not a language model", file=f.rel, line=line,
                    hint="use @predict for onnx, python and protocol = \"http\" models",
                ))
            elif short == "embed" and not models[model].embedding:
                out.append(Diagnostic.of(
                    "F404", f"@embed uses model {model!r}, which is not an embedding model", file=f.rel, line=line,
                    hint=f"set embedding = true on [models.{model}], or use @chat or @generate",
                ))
            elif short != "embed" and models[model].embedding:
                out.append(Diagnostic.of(
                    "F404", f"@{short} uses model {model!r}, which is an embedding model", file=f.rel, line=line,
                    hint="use @embed for embedding models",
                ))


def _model_arg(deco: ast.Call, *, positional: bool) -> ast.Constant | None:
    """The string constant naming the model of an AI decorator: the `model=` keyword, or for `@predict` also its first
    positional argument. None when it is not a literal string."""
    node: ast.expr | None = next((kw.value for kw in deco.keywords if kw.arg == "model"), None)
    if node is None and positional and deco.args:
        node = deco.args[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node
    return None


def is_llm(config: object, model: str) -> bool:
    """True when `model` in a valid config is a language model: a built-in LLM provider, or a custom provider whose
    protocol is not "http" (the pricing kinds of epigram.config)."""
    from epigram.config import LLM_PROVIDERS

    m = config.models[model]  # type: ignore[attr-defined]
    if m.provider in LLM_PROVIDERS:
        return True
    if m.provider in ("onnx", "python"):
        return False
    p = config.providers.get(m.provider)  # type: ignore[attr-defined]
    return p is None or p.protocol != "http"


# -- guards and prompt references (F406 to F409) ---------------------------------------------------------------
GUARD_CALLS = ("input", "output", "custom")
_PROMPT_REF = re.compile(r"^([a-z0-9_-]{1,64})@(v[1-9]\d*)$")


def _guard_call(deco: ast.expr, aliases: dict[str, str]) -> str | None:
    """``"input"``, ``"output"``, ``"custom"`` (or a misspelled name) when the decorator is ``guard.<name>`` of epigram."""
    name = dotted(deco.func if isinstance(deco, ast.Call) else deco, aliases)
    for prefix in ("epigram.guard.guard.", "epigram.guard."):
        if name is not None and name.startswith(prefix):
            return name[len(prefix):]
    return None


def _literal(node: ast.expr) -> tuple[bool, object]:
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return False, None


def _guard_problems(which: str, call: ast.Call, models: Iterable[str] | None) -> list[tuple[int, str, str | None]]:
    """(line, message, hint) for one `guard.<which>(...)` call, from its literal arguments only."""
    from epigram.conventions import guards as conv
    from epigram.guard import guard

    if which not in GUARD_CALLS:
        hint = _did_you_mean(which, GUARD_CALLS) or "use guard.input, guard.output or guard.custom"
        return [(call.lineno, f"epigram has no guard.{which}", hint)]
    params = inspect.signature(getattr(guard, which)).parameters.values()
    options = [p.name for p in params if p.kind is inspect.Parameter.KEYWORD_ONLY]
    out: list[tuple[int, str, str | None]] = []
    allowed_positional = 1 if which == "custom" else 0
    if len(call.args) > allowed_positional:
        out.append((call.lineno, f"guard.{which} takes its options by name", f"options: {', '.join(options)}"))
    for kw in call.keywords:
        if kw.arg is None or (which == "custom" and kw.arg == "fn"):
            continue
        line = kw.value.lineno
        if kw.arg not in options:
            hint = _did_you_mean(kw.arg, options) or f"guard.{which} accepts: {', '.join(options)}"
            out.append((line, f"guard.{which} has no option {kw.arg!r}", hint))
            continue
        known, value = _literal(kw.value)
        if not known:
            continue
        try:  # the same validators, and so the same messages, as discovery and startup
            if kw.arg == "pii":
                conv._pii(which, value)
            elif kw.arg == "detectors":
                conv._detectors(which, value)
            elif kw.arg == "max_chars":
                conv._max_chars(value)
            elif kw.arg == "on_fail":
                model = conv.parse_on_fail(value).model
                if model is not None and models is not None and model not in models:
                    out.append((line, f"guard.output on_fail {value!r}: model {model!r} is not defined in epigram.toml",
                                _did_you_mean(model, models)))
            elif kw.arg == "on" and value not in ("input", "output"):
                out.append((line, f'guard.custom on must be "input" or "output"; got {value!r}', None))
        except conv.GuardOptionError as exc:
            out.append((line, str(exc), None))
    return out


def _guard_file(f: SourceFile, tree: ast.Module, index: ProjectIndex, out: list[Diagnostic]) -> None:
    """F406: misuse of the guard decorators, read from the source so every one is reported, imports or not."""
    from epigram.conventions import guards as conv
    from epigram.conventions.routing import HTTP_METHODS, is_route_file

    aliases = import_aliases(tree, f.module)
    models = index.config.models if index.config is not None else None
    in_routes = f.rel.startswith("app/routes/") and is_route_file(Path(f.rel).relative_to("app/routes"))
    top_level = {id(n) for n in tree.body}

    def f406(line: int, message: str, hint: str | None) -> None:
        out.append(Diagnostic.of("F406", message, file=f.rel, line=line, hint=hint))

    for node in walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        kinds: set[str] = set()
        guards: list[tuple[str, ast.expr]] = []
        for deco in node.decorator_list:
            which = _guard_call(deco, aliases)
            if which is not None:
                guards.append((which, deco))
                continue
            name = dotted(deco.func if isinstance(deco, ast.Call) else deco, aliases)
            if name in ("epigram.chat", "epigram.generate", "epigram.embed", "epigram.predict"):
                kinds.add(name.removeprefix("epigram."))
        if not guards:
            continue
        seen: set[str] = set()
        for which, deco in guards:
            if not isinstance(deco, ast.Call):
                f406(deco.lineno, f"guard.{which} must be called, for example @guard.{which}(...)", None)
                continue
            for problem in _guard_problems(which, deco, models):
                f406(*problem)
            if which in ("input", "output"):
                if which in seen:
                    f406(deco.lineno, f"guard.{which} is applied more than once to the same route", None)
                seen.add(which)
        if "predict" in kinds:
            for which, deco in guards:
                schema = next((kw for kw in deco.keywords if kw.arg == "schema"), None) if (
                    which == "output" and isinstance(deco, ast.Call)) else None
                if schema is not None and not (isinstance(schema.value, ast.Constant) and schema.value.value is None):
                    f406(schema.value.lineno, conv.SCHEMA_ON_PREDICT, "remove schema=; the route's output= model is "
                         "validated already")
        plain = not kinds and in_routes and id(node) in top_level and node.name in HTTP_METHODS
        if "embed" in kinds or plain:
            what = "@embed routes" if "embed" in kinds else "plain routes"
            f406(guards[0][1].lineno, f"guards cannot be used on {what}; they guard @chat, @generate and @predict routes",
                 None)


def _prompt_versions(root: Path) -> dict[str, list[str]]:
    """``{name: [version, ...]}`` from the files ``prompts/<name>.<version>.md``."""
    out: dict[str, list[str]] = {}
    directory = root / "prompts"
    for p in sorted(directory.glob("*.md")) if directory.is_dir() else []:
        m = _PROMPT_REF.match(p.stem.replace(".", "@", 1))
        if m:
            out.setdefault(m.group(1), []).append(m.group(2))
    return out


def _prompt_file(f: SourceFile, tree: ast.Module, versions: dict[str, list[str]], out: list[Diagnostic]) -> None:
    """F408: a `prompt="name@vN"` route option or a literal `ctx.prompt(...)` call naming a missing prompt file."""
    aliases = import_aliases(tree, f.module)

    def f408(line: int, message: str, name: str | None = None) -> None:
        if name in versions:
            hint = f"versions of {name!r}: {', '.join(versions[name])}"
        else:
            hint = (name and _did_you_mean(name, versions)) or "add the file prompts/<name>.<version>.md"
        out.append(Diagnostic.of("F408", message, file=f.rel, line=line, hint=hint))

    for node in walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = dotted(node.func, aliases)
        if target in ("epigram.chat", "epigram.generate"):
            for kw in node.keywords:
                known, ref = _literal(kw.value) if kw.arg == "prompt" else (False, None)
                if not known or ref is None:
                    continue
                m = _PROMPT_REF.match(ref) if isinstance(ref, str) else None
                if m is None:
                    f408(kw.value.lineno, f'prompt= must be "name@vN" (an explicit version); got {ref!r}')
                elif m.group(2) not in versions.get(m.group(1), []):
                    f408(kw.value.lineno, f"prompt {ref!r} does not exist", m.group(1))
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "prompt"
                and (dotted(fn.value, {}) or "").split(".")[-1] == "ctx"):
            continue
        given: dict[str, ast.expr] = dict(zip(("name", "version"), node.args, strict=False))
        given.update({kw.arg: kw.value for kw in node.keywords if kw.arg is not None})
        known, name = _literal(given["name"]) if "name" in given else (False, None)
        if not known or not isinstance(name, str):
            continue
        known, version = _literal(given["version"]) if "version" in given else (True, None)
        if name not in versions:
            f408(node.lineno, f"prompt {name!r} does not exist", name)
        elif known and version is not None and version not in versions[name]:
            f408(node.lineno, f"prompt '{name}@{version}' does not exist", name)


def _local_models(config: object, start: Iterable[str]) -> list[str]:
    """The models reachable from ``start`` (fallbacks and canaries included) that run on the local engine."""
    todo, seen = list(start), set()
    while todo:
        name = todo.pop()
        m = config.models.get(name)  # type: ignore[attr-defined]
        if m is None or name in seen:
            continue
        seen.add(name)
        todo += [n for n in (*m.fallback, m.canary) if n]
    return sorted(n for n in seen if config.models[n].provider == "local")  # type: ignore[attr-defined]


def _route_guard_checks(index: ProjectIndex) -> list[Diagnostic]:
    """F407 to F410 and F808 for guards, which need the discovered routes (the schema class, the decorator metadata) and
    the config."""
    from epigram.conventions.guards import GuardOptionError, guard_warnings, parse_on_fail, route_guards
    from epigram.decorators import GUARD_ATTR

    routes = index.extra.get("routes") or []
    out = list(guard_warnings(routes, index.root, index.config))
    if index.config is None:
        return out
    for spec in routes:
        try:
            route_guards(spec, index.config, index.root)
        except GuardOptionError as exc:
            if exc.code == "F410":  # the others are read from the source (_guard_file)
                out.append(Diagnostic.of(exc.code, f"route {spec.method.upper()} {spec.path}: {exc}",
                                         file=_rel(index, str(spec.file))))
        output = (getattr(spec.handler, GUARD_ATTR, None) or {}).get("output") or {}
        schema = output.get("schema")
        if schema is None:
            continue
        start = [spec.options.get("model")]
        with contextlib.suppress(GuardOptionError):
            start.append(parse_on_fail(output.get("on_fail", "block")).model)
        local = _local_models(index.config, [n for n in start if n])
        if not local:
            continue
        from epigram.guard.grammar import UnsupportedSchema, compile_schema

        rel = _rel(index, str(spec.file))
        line = getattr(getattr(inspect.unwrap(spec.handler), "__code__", None), "co_firstlineno", None)
        try:
            compile_schema(schema.model_json_schema())
        except UnsupportedSchema as exc:
            out.append(dataclasses.replace(
                exc.diagnostic(file=rel, line=line),
                hint=f"simplify {schema.__name__}, or use a hosted model (local here: {', '.join(local)})",
            ))
    return out


def api_stage(index: ProjectIndex) -> list[Diagnostic]:
    symbols = _manifest()
    submodules = _epigram_submodules()
    out: list[Diagnostic] = []
    versions = _prompt_versions(index.root)
    for f in index.files.values():
        if not index.in_scope(f.rel):
            continue
        if f.tree is None:
            if f.rel.startswith("app/"):
                err = f.error
                out.append(Diagnostic.of(
                    "F201", f"{f.rel}: cannot be parsed: {err.msg if err else 'unreadable'}", file=f.rel,
                    line=getattr(err, "lineno", None),
                ))
            continue
        _api_file(f, f.tree, symbols, submodules, index, out)
        if f.rel.startswith("app/"):
            _guard_file(f, f.tree, index, out)
            _prompt_file(f, f.tree, versions, out)
    return [*out, *_route_guard_checks(index)]


# -- rules (F5xx) ----------------------------------------------------------------------------------------------
def rules_stage(index: ProjectIndex) -> list[Diagnostic]:
    from epigram.check.rules import RULES

    out: list[Diagnostic] = []
    for rule in RULES:
        out.extend(rule(index))
    return out


# -- policy and ledger (F7xx, F8xx) ----------------------------------------------------------------------------
def _f803(index: ProjectIndex) -> list[Diagnostic]:
    """`log_prompts = "full"` in the base config (it applies to every profile without its own value) or in a
    `[profile.<name>]` other than dev."""
    toml = index.toml
    if not isinstance(toml, dict):
        return []
    out: list[Diagnostic] = []

    def full(table: object) -> bool:
        return isinstance(table, dict) and isinstance(table.get("storage"), dict) and (
            table["storage"].get("log_prompts") == "full"
        )

    hint = 'use log_prompts = "redacted" or "off" outside dev, and set "full" under [profile.dev.storage] only'
    if full(toml):
        out.append(Diagnostic.of(
            "F803", 'log_prompts = "full" in [storage] applies to every profile, not only dev', file="epigram.toml",
            line=index.line_of("log_prompts"), hint=hint,
        ))
    profiles = toml.get("profile")
    if isinstance(profiles, dict):
        for name, table in profiles.items():
            if name != "dev" and full(table):
                out.append(Diagnostic.of(
                    "F803", f'log_prompts = "full" in profile {name!r}', file="epigram.toml", hint=hint,
                ))
    return out


def _f802(index: ProjectIndex) -> list[Diagnostic]:
    """One warning per `[check]` entry that disables a code or changes its severity (in the checked profile)."""
    from epigram.check.engine import FIXED_CODES

    cfg = getattr(index.config, "check", None)
    if cfg is None:
        return []

    def note(code: str) -> str:
        return ". This has no effect: the code cannot be turned off or changed" if code in FIXED_CODES else ""

    out = []
    for code in cfg.disable:
        out.append(Diagnostic.of(
            "F802", f"[check] disables {code} ({CODES[code].title}){note(code)}", file="epigram.toml",
            line=index.line_of("disable"), hint="remove it from [check] disable to turn the rule back on",
        ))
    for code, severity in cfg.severity.items():
        out.append(Diagnostic.of(
            "F802", f"[check] changes the severity of {code} to {severity} (default {CODES[code].severity}){note(code)}",
            file="epigram.toml", line=index.line_of("severity"), hint="remove it from [check] severity to use the default",
        ))
    return out


def _f801(index: ProjectIndex) -> list[Diagnostic]:
    """One warning per `unsafe_*` opt-out on a discovered route (decorator options and ``@epigram.policy``)."""
    from epigram.runtime.policy import opt_outs

    routes = index.extra.get("routes")
    if not routes:
        return []
    out = []
    for r in opt_outs(routes):
        out.append(Diagnostic.of(
            "F801", f"route {r.route} opts out of {r.bypasses} with {r.option}=True", file=_rel(index, str(r.file)),
            line=r.line, hint=f"remove {r.option} to put the route back under the policy pack",
        ))
    return out


def _f701(index: ProjectIndex) -> list[Diagnostic]:
    """The risk ledger: computed, written to `.epigram/ledger.json`, one info diagnostic per entry. Not written
    when epigram.toml or route discovery failed (the ledger would be incomplete and would lose its `since` values)."""
    from epigram import ledger as ledger_mod

    complete = index.config is not None and "routes" in index.extra
    entries = ledger_mod.build(index, persist=complete)
    index.extra["ledger"] = entries
    out = []
    for e in entries:
        file, _, line = e["where"].rpartition(":")
        out.append(Diagnostic.of(
            "F701", f"{e['kind']}: {'; '.join(e['bypasses'])} (since {e['since']})", file=file,
            line=int(line) if line.isdigit() else None,
            hint="review it, or remove it to go back to what epigram manages; see `epigram check --owned`",
        ))
    return out


def _f804(index: ProjectIndex) -> list[Diagnostic]:
    """`@cache(per_tenant=False)` on a route: cached answers are shared across tenants (also a ledger entry)."""
    from epigram.ledger import shared_cache_uses

    return [Diagnostic.of(
        "F804", "@cache(per_tenant=False) shares cached answers across tenants", file=rel, line=line,
        hint="remove per_tenant=False (the default scopes the cache by tenant) unless the answers hold no tenant data",
    ) for rel, line in shared_cache_uses(index)]


def _f805(index: ProjectIndex) -> list[Diagnostic]:
    """`[observe.otlp] include_text = true` with an endpoint: prompt and output text leaves the process."""
    from epigram.ledger import text_export_line

    line = text_export_line(index)
    if line is None:
        return []
    return [Diagnostic.of(
        "F805", "[observe.otlp] include_text = true sends prompt and output text to the OTLP endpoint",
        file="epigram.toml", line=line,
        hint="set include_text = false: spans then carry no text (the default); text is still redacted per log_prompts",
    )]


def _f806(index: ProjectIndex) -> list[Diagnostic]:
    """A `[guard]` default weakened in the checked profile (found when the config loads; also a ledger entry)."""
    return [_guard_line(d, index) for d in index.extra.get("weakened", [])]


# Policy and ledger checks, each ``(index) -> list[Diagnostic]``.
POLICY_CHECKS: list[Callable[[ProjectIndex], list[Diagnostic]]] = [_f801, _f802, _f803, _f804, _f805, _f806, _f701]


def policy_stage(index: ProjectIndex) -> list[Diagnostic]:
    out: list[Diagnostic] = []
    for check in POLICY_CHECKS:
        out.extend(check(index))
    return out


# -- types (F602, F603) ----------------------------------------------------------------------------------------
def _targets(index: ProjectIndex) -> list[str]:
    if index.scope is not None:
        return sorted(r for r in index.scope if r.endswith(".py"))
    return [d for d in ("app", "tests") if (index.root / d).is_dir()]


def _rel(index: ProjectIndex, file: str) -> str:
    try:
        return Path(file).resolve().relative_to(index.root).as_posix()
    except (ValueError, OSError):
        return file


def parse_pyright(index: ProjectIndex, text: str) -> list[Diagnostic]:
    """F602 from `pyright --outputjson` (lines in its JSON are 0-based)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return [Diagnostic.of("F602", f"pyright output could not be read: {text.strip()[:200]}")]
    out = []
    for d in data.get("generalDiagnostics", []):
        if d.get("severity") != "error":
            continue
        line = d.get("range", {}).get("start", {}).get("line")
        rule = f" [{d['rule']}]" if d.get("rule") else ""
        out.append(Diagnostic.of(
            "F602", f"{d.get('message', '').splitlines()[0]}{rule}", file=_rel(index, d.get("file", "")),
            line=line + 1 if isinstance(line, int) else None,
        ))
    return out


def parse_mypy(index: ProjectIndex, text: str) -> list[Diagnostic]:
    """F602 from mypy's default output: ``path:line: error: message  [code]``."""
    out = []
    for raw in text.splitlines():
        parts = raw.split(":", 3)
        if len(parts) < 4 or parts[2].strip() != "error" or not parts[1].strip().isdigit():
            continue
        out.append(Diagnostic.of(
            "F602", parts[3].strip(), file=_rel(index, parts[0]), line=int(parts[1]),
        ))
    return out


def types_stage(index: ProjectIndex) -> list[Diagnostic]:
    import importlib.util

    targets = _targets(index)
    if not targets:
        return []
    pyright = shutil.which("pyright")
    if pyright:
        res = subprocess.run([pyright, "--outputjson", *targets], cwd=index.root, capture_output=True, text=True,
                             check=False)
        return parse_pyright(index, res.stdout)
    if importlib.util.find_spec("mypy") is not None:
        res = subprocess.run(
            [sys.executable, "-m", "mypy", "--no-error-summary", "--no-pretty", "--no-color-output", *targets],
            cwd=index.root, capture_output=True, text=True, check=False,
        )
        return parse_mypy(index, res.stdout)
    raise Skipped([Diagnostic.of(
        "F603", "no type checker found (pyright on PATH or mypy in this Python); type checks skipped",
        hint="install pyright or mypy in the project environment to enable type checks",
    )])


# -- tests (F601) ----------------------------------------------------------------------------------------------
def _nodeid(case: dict[str, str]) -> str:
    file = case.get("file") or ""
    name = case.get("name") or "?"
    classname = case.get("classname") or ""
    module = file[:-3].replace("/", ".") if file.endswith(".py") else ""
    rest = classname[len(module) + 1:] if module and classname.startswith(module + ".") else ""
    return "::".join(p for p in (file or classname, rest.replace(".", "::"), name) if p)


def parse_junit(index: ProjectIndex, path: Path) -> list[Diagnostic]:
    import xml.etree.ElementTree as ET

    out: list[Diagnostic] = []
    tree = ET.parse(path)
    for case in tree.iter("testcase"):
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        if problem is None:
            continue
        nodeid = _nodeid(case.attrib)
        reason = (problem.get("message") or "").strip().splitlines()
        line = case.get("line")
        out.append(Diagnostic.of(
            "F601", f"test failed: {nodeid}" + (f": {reason[0][:200]}" if reason else ""),
            file=case.get("file") or None, line=int(line) + 1 if line and line.isdigit() else None,
            hint=f"run `epigram test {nodeid}` to see the full output",
        ))
    return out


def tests_stage(index: ProjectIndex) -> list[Diagnostic]:
    """Run the project's tests with the `epigram test` machinery (pytest with epigram.testing) in a child process,
    so the project's modules and the tests never share this process."""
    from epigram.cli.cmd_test import NO_PYTEST, NO_PYTEST_HINT, has_pytest

    if not has_pytest():  # an error, not a skip: a full check that ran no tests must not pass
        return [Diagnostic.of("F601", NO_PYTEST, hint=NO_PYTEST_HINT)]
    with tempfile.TemporaryDirectory(prefix="epigram-check-") as tmp:
        report = Path(tmp) / "junit.xml"
        cmd = [sys.executable, "-m", "pytest", "-p", "epigram.testing", "-q", "-p", "no:cacheprovider",
               "-o", "junit_family=xunit1", f"--junitxml={report}"]
        env = dict(os.environ)
        res = subprocess.run(cmd, cwd=index.root, capture_output=True, text=True, check=False, env=env)
        if res.returncode == 5:  # no tests collected
            return []
        out = parse_junit(index, report) if report.exists() else []
        if res.returncode != 0 and not out:
            tail = (res.stdout + res.stderr).strip().splitlines()[-1:] or [""]
            out.append(Diagnostic.of(
                "F601", f"pytest exited with code {res.returncode}: {tail[0][:200]}",
                hint="run `epigram test` to see the full output",
            ))
        return out
