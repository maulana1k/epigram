"""Project rules for `epigram check`.

``RULES`` is a list of pure functions ``(ProjectIndex) -> Iterable[Diagnostic]`` over the parsed project. A rule
reports on every file it covers; the engine drops diagnostics outside ``PATHS`` and applies ``[check]`` disable and
severity settings.

| Code | Files | Finds |
|---|---|---|
| F501 | app/ | a provider SDK import |
| F502 | app/ | a secret-like string literal |
| F503 | app/routes/ | an AI route that no file under tests/ names (path string) or imports |
| F504 | app/ | a blocking call inside an ``async def`` |
| F505 | app/services/ | an import of a route module |
| F506 | app/, tests/ (and data files under tests/fixtures/) | a string the PII scanner flags (known test values allowed) |
| F507 | app/ | a direct read of a provider key environment variable (bypasses ``key_source``) |
| F508 | prompts/ | a prompt that no suite under evals/ targets (``prompt = "<name>"``) |
| F509 | app/routes/ | a long prompt text literal (move it to prompts/) |
| F510 | the rule's ``in`` path | an import forbidden by ``[[check.forbid_import]]`` |
| F511 | app/domain/ | an import of an adapter, a route, epigram.models, epigram.runtime, a provider SDK, an HTTP client or storage |

F512 to F519 follow values through a function: see ``epigram.check.flow_rules``. F520 (app/) finds an import of a package that
the image will not have: see ``epigram.check.packages``.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from epigram.check.flow_rules import FLOW_RULES
from epigram.check.index import (
    ProjectIndex,
    SourceFile,
    dotted,
    import_aliases,
    imported_modules,
    matches_module,
    walk,
)
from epigram.check.packages import missing_package
from epigram.diagnostics import Diagnostic

Rule = Callable[[ProjectIndex], Iterable[Diagnostic]]

PROVIDER_SDKS = ("openai", "anthropic", "google.generativeai", "google.genai", "mistralai", "cohere", "groq")
SECRET_NAME_PARTS = ("key", "token", "secret", "password", "authorization")
SECRET_PREFIXES = (
    "sk-", "sk-ant-", "sk_live_", "rk_live_", "AKIA", "AIza", "ghp_", "gho_", "github_pat_", "glpat-", "xox",
)
SECRET_MIN_LEN = 16
# A name with one of these (letters and digits only, lower case) is always a credential. "key" and "token" alone also
# name cache keys, sort keys and token types.
CREDENTIAL_NAMES = (
    "secret", "password", "authorization", "bearer", "apikey", "accesskey", "privatekey", "signingkey", "encryptionkey",
    "masterkey", "accesstoken", "authtoken", "refreshtoken", "sessiontoken",
)
BLOCKING_CALLS = ("time.sleep", "urllib.request.urlopen", "subprocess.run", "subprocess.call")
BLOCKING_MODULES = ("requests",)  # any call into the module
AI_DECORATORS = ("epigram.chat", "epigram.generate", "epigram.embed")
ROUTE_PACKAGES = ("app.routes", "epigram_app.routes")

_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _app_files(index: ProjectIndex) -> Iterator[SourceFile]:
    """The files under app/ to report on. For rules that judge each file alone: with PATHS, the others are skipped."""
    return (f for f in index.under("app") if index.in_scope(f.rel))


def _unique(diags: Iterable[Diagnostic]) -> Iterator[Diagnostic]:
    seen: set[tuple[str, str | None, int | None]] = set()
    for d in diags:
        key = (d.code, d.file, d.line)
        if key not in seen:
            seen.add(key)
            yield d


# -- F501 provider SDK in app/ ---------------------------------------------------------------------------------
def provider_sdk(index: ProjectIndex) -> Iterable[Diagnostic]:
    def found() -> Iterator[Diagnostic]:
        for f in _app_files(index):
            for name, line in imported_modules(f):
                sdk = next((m for m in PROVIDER_SDKS if matches_module(name, m)), None)
                if sdk is not None:
                    yield Diagnostic.of(
                        "F501", f"{f.rel} imports the provider SDK {sdk!r}", file=f.rel, line=line,
                        hint="call models through ctx.model so epigram applies limits, budgets, fallback and logging",
                    )

    return list(_unique(found()))


# -- F502 secret-like literal ----------------------------------------------------------------------------------
_BEARER = re.compile(r"^bearer\s+", re.IGNORECASE)


def _secret_part(value: str) -> str:
    """The credential in a literal: an `Authorization` value like "Bearer <token>" is judged on the token."""
    return _BEARER.sub("", value, count=1)


def _looks_secret(value: str) -> bool:
    value = _secret_part(value)
    return (
        len(value) >= SECRET_MIN_LEN
        and not any(c.isspace() for c in value)
        and not _ENV_NAME.match(value)  # an environment variable name, not its value
        and not (value.startswith("<") and value.endswith(">"))  # a placeholder
    )


def _secret_name(name: str) -> bool:
    return any(part in name.lower() for part in SECRET_NAME_PARTS)


def _plain_words(name: str, value: str) -> bool:
    """"orders:list:by-status" under a name like CACHE_KEY: lower-case words, not a credential."""
    if any(part in re.sub(r"[^a-z0-9]", "", name.lower()) for part in CREDENTIAL_NAMES):
        return False
    pieces = re.split(r"[-_:./]", value)
    words = [p for p in pieces if re.fullmatch(r"[a-z]{2,}", p)]
    return len(words) >= 2 and all(p in words or re.fullmatch(r"v?\d{1,3}", p) for p in pieces)


def _target_names(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    out = []
    for t in targets:
        if isinstance(t, ast.Name):
            out.append(t.id)
        elif isinstance(t, ast.Attribute):
            out.append(t.attr)
    return out


def _named_literals(tree: ast.AST) -> Iterator[tuple[str, str, ast.Constant]]:
    """(how it is named, the name, the string constant) for every string bound to a name: assignment targets,
    dict keys (`{"api_key": "..."}`, `{"Authorization": "Bearer ..."}`) and keyword arguments (`api_key="..."`)."""
    def text(node: ast.AST | None) -> ast.Constant | None:
        return node if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    for node in walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and (value := text(node.value)) is not None:
            for name in _target_names(node):
                yield "assigned to", name, value
        elif isinstance(node, ast.Dict):
            for key, val in zip(node.keys, node.values, strict=True):
                if (k := text(key)) is not None and (value := text(val)) is not None:
                    yield "for the key", k.value, value
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg is not None and (value := text(kw.value)) is not None:
                    yield "passed as", kw.arg, value


def secret_literal(index: ProjectIndex) -> Iterable[Diagnostic]:
    hint = ("keep secrets out of code: provider keys come from the environment via `api_key_env` in epigram.toml; "
            "other secrets from os.environ")
    out: list[Diagnostic] = []
    for f, tree in index.parsed(_app_files(index)):
        flagged: set[int] = set()  # id() of constants already reported
        for how, name, value in _named_literals(tree):
            if (id(value) not in flagged and _secret_name(name) and _looks_secret(value.value)
                    and not _plain_words(name, value.value)):
                flagged.add(id(value))
                out.append(Diagnostic.of(
                    "F502", f"secret-like string literal {how} {name!r}", file=f.rel, line=value.lineno, hint=hint,
                ))
        for node in walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)) or id(node) in flagged:
                continue
            candidate = _secret_part(node.value)
            if candidate.startswith(SECRET_PREFIXES) and _looks_secret(candidate):
                prefix = next(p for p in sorted(SECRET_PREFIXES, key=len, reverse=True) if candidate.startswith(p))
                out.append(Diagnostic.of(
                    "F502", f"string literal starts with the API key prefix {prefix!r}", file=f.rel, line=node.lineno,
                    hint=hint,
                ))
    return out


# -- F503 AI route without a test ------------------------------------------------------------------------------
def _ai_routes(index: ProjectIndex) -> Iterator[tuple[SourceFile, str, int]]:
    """(file, URL path, line) of every AI route (a module-level function decorated with @chat/@generate/@embed)."""
    from epigram.conventions.routing import is_route_file, path_for

    routes_dir = index.root / "app" / "routes"
    for f, tree in index.parsed(index.under("app/routes")):
        rel_to_routes = Path(f.rel).relative_to("app/routes")
        if not is_route_file(rel_to_routes):
            continue
        aliases = import_aliases(tree, f.module)
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                target = deco.func if isinstance(deco, ast.Call) else deco
                if dotted(target, aliases) in AI_DECORATORS:
                    yield f, path_for(routes_dir / rel_to_routes, routes_dir), node.lineno
                    break


def _path_pattern(path: str) -> re.Pattern[str]:
    """The route path as it appears in a test: `{param}` segments match any concrete value."""
    parts = re.split(r"(\{[^}]+\})", path)
    body = "".join(r"[^/\"'\s?#]+" if p.startswith("{") and p.endswith("}") else re.escape(p) for p in parts)
    return re.compile(body + r"(?=[\"'?#]|$)", re.MULTILINE)


def route_without_test(index: ProjectIndex) -> Iterable[Diagnostic]:
    tests = list(index.under("tests"))
    imported: set[str] = set()
    for t in tests:
        imported.update(name for name, _ in imported_modules(t))
    out = []
    for f, path, line in _ai_routes(index):
        module = f.module or ""
        names = {module, "epigram_app" + module[len("app"):]} if module.startswith("app.") else {module}
        if names & imported:
            continue
        pattern = _path_pattern(path)
        if any(pattern.search(t.text) for t in tests):
            continue
        out.append(Diagnostic.of(
            "F503", f"AI route POST {path} has no test", file=f.rel, line=line,
            hint=f"add a test under tests/ that calls {path!r} (see tests/ in a new project for an example)",
        ))
    return out


# -- F504 blocking call in async code --------------------------------------------------------------------------
def _calls_in(fn: ast.AsyncFunctionDef) -> Iterator[ast.Call]:
    """Calls in the function body, not in nested functions or classes (those run elsewhere or are reported
    on their own)."""
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _async_hint(name: str) -> str:
    if name == "time.sleep":
        return "write `await asyncio.sleep(...)`"
    other = "asyncio.create_subprocess_exec" if name.startswith("subprocess.") else "httpx.AsyncClient"
    return f"use {other}, or run it in a thread with asyncio.to_thread"


def blocking_call(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for f, tree in index.parsed(_app_files(index)):
        aliases = import_aliases(tree, f.module)
        for fn in walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            for call in _calls_in(fn):
                name = dotted(call.func, aliases)
                if name is None:
                    continue
                if name in BLOCKING_CALLS or any(matches_module(name, m) and name != m for m in BLOCKING_MODULES):
                    out.append(Diagnostic.of(
                        "F504", f"blocking call {name}() inside async function {fn.name!r}: all other requests wait for it",
                        file=f.rel, line=call.lineno,
                        hint=_async_hint(name),
                    ))
    return sorted(_unique(out), key=lambda d: (d.file or "", d.line or 0))


# -- F505 service imports a route module -----------------------------------------------------------------------
def service_imports_route(index: ProjectIndex) -> Iterable[Diagnostic]:
    def found() -> Iterator[Diagnostic]:
        for f in index.under("app/services"):
            for name, line in imported_modules(f):
                if any(matches_module(name, pkg) for pkg in ROUTE_PACKAGES):
                    yield Diagnostic.of(
                        "F505", f"service module {f.rel} imports the route module {name!r}", file=f.rel, line=line,
                        hint="move the shared code into a service; routes import services, not the other way round",
                    )

    return list(_unique(found()))


# -- F506 personal-data-like literal ---------------------------------------------------------------------------
# Kinds F506 reports: `secret` is F502's job. Matched values are never put in a message.
PII_KINDS = ("email", "phone", "card", "nik", "npwp", "iban")
# Domains reserved for examples and tests (RFC 2606, RFC 6761): an address there is a known test value.
TEST_EMAIL_DOMAINS = ("example.com", "example.net", "example.org")
TEST_EMAIL_SUFFIXES = (".example", ".test", ".invalid", ".localhost")
# Card numbers that payment processors publish for testing.
TEST_CARDS = frozenset({"4111111111111111", "4242424242424242"})
FIXTURE_SUFFIXES = (".json", ".jsonl", ".txt", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".xml", ".md")
FIXTURE_MAX_BYTES = 4 * 1024 * 1024  # larger data files are skipped


def _known_test_value(kind: str, value: str) -> bool:
    if kind == "email":
        domain = value.rsplit("@", 1)[-1].lower().rstrip(".")
        return domain in TEST_EMAIL_DOMAINS or domain.endswith(TEST_EMAIL_SUFFIXES) or any(
            domain.endswith("." + d) for d in TEST_EMAIL_DOMAINS)
    if kind == "card":
        return "".join(c for c in value if c.isdigit()) in TEST_CARDS
    return False


def _pii_hits(text: str) -> list[tuple[str, int]]:
    """(kind, code point offset) of each flagged value that is not a known test value."""
    from epigram import pii

    return [(s.kind, s.start) for s in pii.scan(text, PII_KINDS)
            if not _known_test_value(s.kind, text[s.start:s.end])]


def _pii_diag(rel: str, line: int, kind: str, where: str) -> Diagnostic:
    return Diagnostic.of(
        "F506", f"{where} looks like personal data ({kind})", file=rel, line=line,
        hint="use synthetic values: an address at example.com, or a generated value (see `epigram pii scan`); "
             "real personal data must not be in code or fixtures",
    )


def pii_literal(index: ProjectIndex) -> Iterable[Diagnostic]:
    out: list[Diagnostic] = []
    for f, tree in index.parsed([*index.under("app"), *index.under("tests")]):
        for node in walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) >= 6:
                for kind, start in _pii_hits(node.value):
                    line = node.lineno + node.value.count("\n", 0, start)
                    out.append(_pii_diag(f.rel, line, kind, "string literal"))
    fixtures = index.root / "tests" / "fixtures"
    if fixtures.is_dir():
        for p in sorted(fixtures.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in FIXTURE_SUFFIXES or any(
                    part.startswith(".") or part == "__pycache__" for part in p.relative_to(index.root).parts):
                continue
            try:
                if p.stat().st_size > FIXTURE_MAX_BYTES:
                    continue
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = p.relative_to(index.root).as_posix()
            for kind, start in _pii_hits(text):
                out.append(_pii_diag(rel, text.count("\n", 0, start) + 1, kind, "fixture data"))
    seen: set[tuple[str | None, int | None, str]] = set()  # one per file, line and kind
    return [d for d in out if (k := (d.file, d.line, d.message)) not in seen and not seen.add(k)]


# -- F507 provider key env var read in app code ----------------------------------------------------------------
DEFAULT_KEY_ENVS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")
_ENV_READERS = ("os.getenv", "os.environ.get", "os.environ.pop", "os.environ.setdefault")


def _provider_key_envs(index: ProjectIndex) -> set[str]:
    names = set(DEFAULT_KEY_ENVS)
    cfg = index.config
    if cfg is not None:
        names.update(p.api_key_env for p in cfg.providers.values() if p.api_key_env)
    elif isinstance(index.toml, dict) and isinstance(index.toml.get("providers"), dict):
        names.update(v["api_key_env"] for v in index.toml["providers"].values()
                     if isinstance(v, dict) and isinstance(v.get("api_key_env"), str))
    return names


def provider_key_env(index: ProjectIndex) -> Iterable[Diagnostic]:
    envs = _provider_key_envs(index)
    out: list[Diagnostic] = []

    def name_of(node: ast.AST | None) -> str | None:
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    for f, tree in index.parsed(_app_files(index)):
        aliases = import_aliases(tree, f.module)
        for node in walk(tree):
            var: str | None = None
            if isinstance(node, ast.Call) and dotted(node.func, aliases) in _ENV_READERS and node.args:
                var = name_of(node.args[0])
            elif isinstance(node, ast.Subscript) and dotted(node.value, aliases) == "os.environ":
                var = name_of(node.slice)
            if var in envs:
                out.append(Diagnostic.of(
                    "F507", f"{f.rel} reads the provider key variable {var} directly", file=f.rel, line=node.lineno,
                    hint="call models through ctx.model; epigram picks the key per model (`key_source` in epigram.toml: "
                         "the app key from api_key_env, or the tenant's own key)",
                ))
    return list(_unique(out))


# -- F508 prompt without an eval suite -------------------------------------------------------------------------
def _suite_prompts(root: Path) -> set[str]:
    """The prompt names the suites target. A suite that does not parse targets nothing (the evals stage says why)."""
    out: set[str] = set()
    for path in sorted((root / "evals").glob("*.toml")):
        try:
            target = tomllib.loads(path.read_text(encoding="utf-8")).get("prompt")
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(target, str):
            out.add(target)
    return out


def prompt_without_suite(index: ProjectIndex) -> Iterable[Diagnostic]:
    from epigram.conventions.prompts import prompt_files

    newest: dict[str, tuple[int, Path]] = {}  # one diagnostic per prompt, on its highest version
    for path in prompt_files(index.root):
        name, _, version = path.stem.rpartition(".")
        if name and version[:1] == "v" and version[1:].isdigit():
            n = int(version[1:])
            if name not in newest or n > newest[name][0]:
                newest[name] = (n, path)
    if not newest:
        return []
    covered = _suite_prompts(index.root)
    return [
        Diagnostic.of(
            "F508", f"prompt {name!r} has no eval suite", file=path.relative_to(index.root).as_posix(),
            hint=f"add one with `epigram generate eval {name}`, or set prompt = \"{name}\" in a suite under evals/",
        )
        for name, (_, path) in sorted(newest.items())
        if name not in covered
    ]


# -- F509 long prompt literal in a route file ------------------------------------------------------------------
# A literal is "long prompt text" at this many characters and words. Docstrings are not counted.
PROMPT_LITERAL_MIN_CHARS = 200
PROMPT_LITERAL_MIN_WORDS = 20


def _text_literals(tree: ast.AST) -> Iterator[tuple[str, int]]:
    """(text, line) of every string literal that is not a bare statement (a docstring). The fixed parts of an
    f-string count as one literal."""
    skip: set[int] = set()
    for node in walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, (ast.Constant, ast.JoinedStr)):
            skip.add(id(node.value))
        if isinstance(node, ast.JoinedStr):
            parts = [v for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            skip.update(id(v) for v in parts)
            if id(node) not in skip:
                yield "".join(v.value for v in parts), node.lineno
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.value, node.lineno


def long_prompt_literal(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for f, tree in index.parsed(index.under("app/routes")):
        for text, line in _text_literals(tree):
            if len(text) >= PROMPT_LITERAL_MIN_CHARS and len(text.split()) >= PROMPT_LITERAL_MIN_WORDS:
                out.append(Diagnostic.of(
                    "F509", f"long prompt text in the route file {f.rel}", file=f.rel, line=line,
                    hint="move it to prompts/ (`epigram generate prompt <name>`), select it with prompt=\"<name>@v1\" "
                         "and read it with ctx.prompt()",
                ))
    return sorted(_unique(out), key=lambda d: (d.file or "", d.line or 0))


# -- F510 team rules -------------------------------------------------------------------------------------------
def forbidden_import(index: ProjectIndex) -> Iterable[Diagnostic]:
    cfg = getattr(index.config, "check", None)
    if cfg is None or not cfg.forbid_import:
        return []
    out = []
    for rule in cfg.forbid_import:
        scope = rule.in_.strip().strip("/").removeprefix("./")
        for f in index.under(scope):
            for name, line in imported_modules(f):
                if matches_module(name, rule.module):
                    out.append(Diagnostic.of(
                        "F510", rule.message, file=f.rel, line=line,
                        hint=f"[[check.forbid_import]] forbids {rule.module!r} in {rule.in_!r}",
                    ))
    return list(_unique(out))


# -- F511 domain imports an adapter, route or runtime module (decision A21) -------------------------------------
# Domain code is pure Python: it depends on ports (typing.Protocol classes in app/ports/) and on nothing that does I/O.
ADAPTER_PACKAGES = ("app.adapters", "epigram_app.adapters")
DOMAIN_FORBIDDEN_EPIGRAM = ("epigram.models", "epigram.runtime")
HTTP_CLIENTS = ("httpx", "requests", "aiohttp")
STORAGE_MODULES = ("epigram.storage", "sqlite3")


def _domain_import_kind(name: str) -> str | None:
    if any(matches_module(name, m) for m in ADAPTER_PACKAGES):
        return "an adapter module"
    if any(matches_module(name, m) for m in ROUTE_PACKAGES):
        return "a route module"
    if any(matches_module(name, m) for m in DOMAIN_FORBIDDEN_EPIGRAM):
        return "the epigram runtime module"
    if any(matches_module(name, m) for m in PROVIDER_SDKS):
        return "the provider SDK"
    if any(matches_module(name, m) for m in HTTP_CLIENTS):
        return "the HTTP client"
    if any(matches_module(name, m) for m in STORAGE_MODULES):
        return "the storage module"
    return None


def domain_imports(index: ProjectIndex) -> Iterable[Diagnostic]:
    def found() -> Iterator[Diagnostic]:
        for f in index.under("app/domain"):
            for name, line in imported_modules(f):
                kind = _domain_import_kind(name)
                if kind is not None:
                    yield Diagnostic.of(
                        "F511", f"domain module {f.rel} imports {kind} {name!r}", file=f.rel, line=line,
                        hint="domain code depends only on ports: define a Protocol in app/ports/, take it as a "
                             "parameter, and put the implementation in app/adapters/<port>/",
                    )

    return list(_unique(found()))


RULES: list[Rule] = [
    provider_sdk,
    secret_literal,
    route_without_test,
    blocking_call,
    service_imports_route,
    pii_literal,
    provider_key_env,
    prompt_without_suite,
    long_prompt_literal,
    forbidden_import,
    domain_imports,
    *FLOW_RULES,
    missing_package,
]
