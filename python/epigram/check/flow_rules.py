"""Rules F512 to F519: bugs that pass a review and a simple test, then fail in production.

Each rule follows values through one function: assignments, string building, lists and the calls it knows. A value that
goes through any other call is no longer followed, and one that was compared with allowed values counts as checked.
When the code is not clear, a rule says nothing: a false alarm costs more than a miss.

| Code | Files | Finds |
|---|---|---|
| F512 | app/routes/ | request text kept in a module variable that is sent to the model |
| F513 | app/ | a model call or ``job.save()`` that is never awaited or read |
| F514 | app/ | an asyncio task that nothing keeps |
| F515 | app/routes/ | request text inside the app's own system message |
| F516 | app/ | a cancellation caught around a model call, after which the code goes on |
| F517 | app/routes/ | ``@cache(per_tenant=False)`` on an answer made from ``ctx.tenant`` or ``ctx.key`` |
| F518 | app/ | model output run as code, as a shell command or as part of a SQL statement |
| F519 | app/jobs/ | ``job.chunks(size=N)`` above ``[policy] max_messages``, embedded in one call |
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from epigram.check.index import ProjectIndex, SourceFile, dotted, import_aliases
from epigram.diagnostics import Diagnostic

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
Labels = frozenset[str]
NONE: Labels = frozenset()

# What a value holds.
REQUEST = "request"  # text from the request body
MODEL = "model"  # text the model wrote
TENANT = "tenant"  # something that depends on ctx.tenant or ctx.key
MIXED = "mixed"  # built from the app's own text and something else
SQL = "sql"  # a string that starts like a SQL statement
CTX, JOB, HANDLE = "ctx", "job", "handle"  # the Context, the Job, a model from ctx.model or ctx.models[...]
PROMPT = "a prompt"  # a prompt file from ctx.prompt()
CHUNK = "chunk"  # one whole chunk of job.chunks(): "chunk:<size>:<line>"
SHARED = "shared:"  # the module variable "shared:<name>"

MODEL_CALLS = ("complete", "stream", "embed", "predict")
ADDERS = ("append", "appendleft", "extend", "insert", "add")
# String and list methods whose result still holds the text of the receiver and the arguments.
KEEPS_TEXT = frozenset({
    "strip", "lstrip", "rstrip", "lower", "upper", "title", "capitalize", "replace", "format", "join", "split",
    "splitlines", "removeprefix", "removesuffix", "copy", "model_copy",
})
KEEPS_TEXT_FUNCTIONS = frozenset({
    "str", "list", "tuple", "dict", "reversed", "sorted", "json.loads", "json.dumps", "epigram.Message",
    "epigram.types.Message",
})
CONTAINERS = frozenset({"list", "dict", "set", "collections.deque", "collections.defaultdict", "collections.OrderedDict"})
AI_DECORATORS = ("epigram.chat", "epigram.generate", "epigram.embed", "epigram.predict")
_SQL_START = re.compile(r"\s*(select|insert\s+into|update|delete\s+from|with|drop|create|alter|replace\s+into)\s",
                        re.IGNORECASE)
_TEXT_TYPE = re.compile(r"\b(str|Message|Any)\b")
_CHECKED_TYPE = re.compile(r"\b(Literal|Annotated|pattern)\b")


@dataclass(slots=True)
class Event:
    """One expression of a function with the values known at that point. ``kind``: ``call`` (any call), ``bare`` (a
    call whose result is not used by its statement) or ``result`` (a returned or yielded value)."""

    kind: str
    node: ast.expr
    env: dict[str, Labels]
    name: str | None = None  # the only name a "bare" call is assigned to


@dataclass(slots=True)
class Flow:
    """Follows values through one function, in statement order. ``env`` maps ``name`` and ``name.attribute`` to the
    labels of the value."""

    aliases: dict[str, str]
    shared: frozenset[str] = frozenset()  # module variables that hold a list, dict or set
    constants: dict[str, ast.Constant] = field(default_factory=dict)  # module variables set to a number or string
    events: list[Event] = field(default_factory=list)
    trying: bool = False  # inside the first pass over a loop body

    # -- values ----------------------------------------------------------------------------------------------------
    def labels(self, node: ast.AST | None, env: dict[str, Labels]) -> Labels:
        if node is None:
            return NONE
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            return frozenset({SHARED + node.id}) if node.id in self.shared else NONE
        if isinstance(node, ast.Attribute):
            return self._attribute(node, env)
        if isinstance(node, ast.Subscript):
            return self._subscript(node, env)
        if isinstance(node, ast.JoinedStr):
            out = self._any(node.values, env)
            fixed = "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
            first = node.values[0] if node.values else None
            return self._built(out, fixed, first)
        if isinstance(node, ast.FormattedValue):
            return self._text(node.value, env)
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, ast.Add | ast.Mod):
                return NONE
            out = self._text(node.left, env) | self._text(node.right, env)
            first = node.left
            while isinstance(first, ast.BinOp):
                first = first.left
            fixed = "".join(n.value for n in (node.left, node.right, first)
                            if isinstance(n, ast.Constant) and isinstance(n.value, str))
            return self._built(out, fixed, first)
        if isinstance(node, ast.Await | ast.Starred | ast.NamedExpr):
            return self.labels(node.value, env)
        if isinstance(node, ast.IfExp):
            return self.labels(node.body, env) | self.labels(node.orelse, env)
        if isinstance(node, ast.BoolOp):
            return self._any(node.values, env)
        if isinstance(node, ast.List | ast.Tuple | ast.Set):
            whole = [e.value for e in node.elts if isinstance(e, ast.Starred)]
            return self._any(node.elts, env) | self._chunks(whole, env)
        if isinstance(node, ast.Dict):
            return self._any(node.values, env)
        if isinstance(node, ast.ListComp | ast.GeneratorExp | ast.SetComp):
            inner = dict(env)
            for gen in node.generators:
                self._bind(gen.target, _without_chunk(self.labels(gen.iter, inner)), inner)
            out = _without_chunk(self.labels(node.elt, inner))
            only = node.generators[0]
            if isinstance(node, ast.ListComp) and len(node.generators) == 1 and not only.ifs:
                out |= self._chunks([only.iter], env)
            return out
        if isinstance(node, ast.Call):
            return self._call(node, env)
        return NONE

    def _any(self, nodes: Iterable[ast.AST], env: dict[str, Labels]) -> Labels:
        out = NONE
        for n in nodes:
            out |= self._text(n, env)
        return out

    def _text(self, node: ast.AST, env: dict[str, Labels]) -> Labels:
        return _without_chunk(self.labels(node, env))

    def _chunks(self, nodes: Iterable[ast.AST], env: dict[str, Labels]) -> Labels:
        return frozenset(x for n in nodes for x in self.labels(n, env) if x.startswith(CHUNK))

    def _built(self, out: Labels, fixed: str, first: ast.AST | None) -> Labels:
        """A string made of fixed text and values."""
        if not out or not fixed.strip():
            return out
        starts = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ""
        return out | {MIXED} | ({SQL} if _SQL_START.match(starts) else set())

    def _attribute(self, node: ast.Attribute, env: dict[str, Labels]) -> Labels:
        path = dotted(node, {})
        if path is not None and path in env:
            return env[path]
        base = self.labels(node.value, env)
        if CTX in base:
            if node.attr in ("tenant", "key"):
                return frozenset({TENANT})
            return frozenset({HANDLE}) if node.attr == "model" else NONE
        if JOB in base:
            return frozenset({CTX}) if node.attr == "ctx" else NONE
        if MODEL in base and node.attr in ("usage", "cost_usd", "finish_reason", "model"):
            return NONE
        if node.attr == "role":
            return NONE
        return base & {REQUEST, MODEL, TENANT, MIXED, SQL}

    def _subscript(self, node: ast.Subscript, env: dict[str, Labels]) -> Labels:
        if (isinstance(node.value, ast.Attribute) and node.value.attr == "models"
                and CTX in self.labels(node.value.value, env)):
            return frozenset({HANDLE})
        base = _without_chunk(self.labels(node.value, env))
        if not isinstance(node.slice, ast.Slice | ast.Constant):  # one entry of a shared dict, such as one per key
            base = frozenset(x for x in base if not x.startswith(SHARED))
        return base - {HANDLE, CTX, JOB}

    def _call(self, node: ast.Call, env: dict[str, Labels]) -> Labels:
        args = [*node.args, *(k.value for k in node.keywords)]
        method = self.model_method(node, env)
        if method is not None:
            return frozenset({MODEL}) if method in ("complete", "stream") else NONE
        given = self._any(args, env)
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("prompt", "render"):
            base = self.labels(node.func.value, env)
            if node.func.attr == "prompt" and CTX in base:
                return frozenset({PROMPT})
            if node.func.attr == "render" and PROMPT in base:  # the file's own text with the values put in
                return self._built(given, "prompt", None)
        name = dotted(node.func, self.aliases)
        if name in KEEPS_TEXT_FUNCTIONS:
            keep = given
            if name in ("list", "tuple", "sorted") and node.args:
                keep |= self._chunks(node.args[:1], env)
            return keep
        if isinstance(node.func, ast.Attribute) and node.func.attr in KEEPS_TEXT:
            out = given | self._text(node.func.value, env)
            if node.func.attr == "format" and isinstance(node.func.value, ast.Constant):
                return self._built(out, str(node.func.value.value), node.func.value)
            return out
        return given & {TENANT}  # a lookup by tenant or key gives tenant data; anything else is not followed

    def model_method(self, node: ast.AST | None, env: dict[str, Labels]) -> str | None:
        """``complete``, ``stream``, ``embed`` or ``predict`` when the node calls it on an epigram model."""
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in MODEL_CALLS
                and HANDLE in self.labels(node.func.value, env)):
            return node.func.attr
        return None

    # -- statements ------------------------------------------------------------------------------------------------
    def _see(self, node: ast.AST | None, env: dict[str, Labels]) -> None:
        """Record the calls inside an expression."""
        at = dict(env)
        for n in _walk(node) if node is not None else ():
            if isinstance(n, ast.Call):
                self.events.append(Event("call", n, at))
            elif isinstance(n, ast.Yield | ast.YieldFrom) and n.value is not None:
                self.events.append(Event("result", n.value, at))
            elif isinstance(n, ast.NamedExpr):
                self._bind(n.target, self.labels(n.value, env), env)

    def _bind(self, target: ast.AST, labels: Labels, env: dict[str, Labels]) -> None:
        if isinstance(target, ast.Name):
            for path in [p for p in env if p.startswith(target.id + ".")]:
                del env[path]
            env[target.id] = labels
        elif isinstance(target, ast.Tuple | ast.List):
            for t in target.elts:
                self._bind(t, _without_chunk(labels), env)
        elif isinstance(target, ast.Starred):
            self._bind(target.value, labels, env)
        elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id in env:
            env[target.value.id] |= _without_chunk(labels)

    def _checked(self, test: ast.AST, env: dict[str, Labels]) -> None:
        """Values compared with others, or given to a function in a condition, count as checked from here on."""
        for n in _walk(test):
            seen: list[ast.AST] = []
            if isinstance(n, ast.Compare):
                seen = [n.left, *n.comparators]
            elif isinstance(n, ast.Call) and dotted(n.func, self.aliases) not in ("len", "isinstance", "bool"):
                seen = [*n.args]
                if isinstance(n.func, ast.Attribute) and n.func.attr not in KEEPS_TEXT:
                    seen.append(n.func.value)
            for value in seen:
                path = dotted(value, {})
                if path is not None and self.labels(value, env) & {REQUEST, MODEL}:
                    env[path] = NONE

    def run(self, body: Iterable[ast.stmt], env: dict[str, Labels]) -> bool:
        """Follow the statements; ``env`` is updated. False when the end of the body is never reached."""
        return all(self._stmt(s, env) for s in body)

    def _stmt(self, s: ast.stmt, env: dict[str, Labels]) -> bool:
        if isinstance(s, FunctionNode):
            inner = dict(env)
            for a in _params(s):
                inner[a.arg] = _param_labels(a, self.aliases)
            self.run(s.body, inner)
            env.pop(s.name, None)
        elif isinstance(s, ast.Expr):
            self._expr(s.value, env)
        elif isinstance(s, ast.Assign | ast.AnnAssign | ast.AugAssign):
            self._assign(s, env)
        elif isinstance(s, ast.Return):
            self._see(s.value, env)
            if s.value is not None:
                self.events.append(Event("result", s.value, dict(env)))
            return False
        elif isinstance(s, ast.Raise):
            self._see(s.exc, env)
            return False
        elif isinstance(s, ast.Break | ast.Continue):
            return False
        elif isinstance(s, ast.If):
            self._see(s.test, env)
            self._checked(s.test, env)
            yes, no = dict(env), dict(env)
            ends = (self.run(s.body, yes), self.run(s.orelse, no))
            _merge(env, [e for e, reached in zip((yes, no), ends, strict=True) if reached] or [yes, no])
            return any(ends)
        elif isinstance(s, ast.For | ast.AsyncFor | ast.While):
            self._loop(s, env)
        elif isinstance(s, ast.With | ast.AsyncWith):
            for item in s.items:
                self._see(item.context_expr, env)
                if item.optional_vars is not None:
                    self._bind(item.optional_vars, NONE, env)
            return self.run(s.body, env)
        elif isinstance(s, ast.Try | ast.TryStar):
            return self._try(s, env)
        elif isinstance(s, ast.Match):
            self._see(s.subject, env)
            path = dotted(s.subject, {})
            if path is not None and self.labels(s.subject, env) & {REQUEST, MODEL}:
                env[path] = NONE
            outs = [dict(env)]
            for case in s.cases:
                outs.append(dict(env))
                self.run(case.body, outs[-1])
            _merge(env, outs)
        elif isinstance(s, ast.Assert):
            self._see(s.test, env)
            self._checked(s.test, env)
        return True

    def _expr(self, value: ast.expr, env: dict[str, Labels]) -> None:
        self._see(value, env)
        if not isinstance(value, ast.Call):
            return
        self.events.append(Event("bare", value, dict(env)))
        fn = value.func
        if isinstance(fn, ast.Attribute) and fn.attr in ADDERS and isinstance(fn.value, ast.Name) and fn.value.id in env:
            env[fn.value.id] |= self._any(value.args, env)

    def _assign(self, s: ast.Assign | ast.AnnAssign | ast.AugAssign, env: dict[str, Labels]) -> None:
        if s.value is None:
            return
        self._see(s.value, env)
        targets = s.targets if isinstance(s, ast.Assign) else [s.target]
        only = targets[0].id if len(targets) == 1 and isinstance(targets[0], ast.Name) else None
        if only is not None and isinstance(s.value, ast.Call):
            self.events.append(Event("bare", s.value, dict(env), only))
        labels = self.labels(s.value, env)
        if isinstance(s, ast.AugAssign):
            labels = self._text(s.target, env) | _without_chunk(labels)
        for t in targets:
            self._bind(t, labels, env)

    def _loop(self, s: ast.For | ast.AsyncFor | ast.While, env: dict[str, Labels]) -> None:
        self._see(s.test if isinstance(s, ast.While) else s.iter, env)
        if isinstance(s, ast.While):
            self._checked(s.test, env)
        else:
            size = self._chunk_size(s, env)
            self._bind(s.target, frozenset({size}) if size else self._text(s.iter, env), env)
        if not self.trying:  # once to see what the body leaves behind, then again with it
            before, first = len(self.events), dict(env)
            self.trying = True
            self.run(s.body, first)
            self.trying = False
            del self.events[before:]
            _merge(env, [dict(env), first])
        again = dict(env)
        self.run(s.body, again)
        _merge(env, [dict(env), again])
        self.run(s.orelse, env)

    def _chunk_size(self, s: ast.For | ast.AsyncFor, env: dict[str, Labels]) -> str | None:
        """The label of the loop variable in ``async for chunk in job.chunks(items, size=N)``."""
        call = s.iter
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "chunks"
                and JOB in self.labels(call.func.value, env)):
            return None
        size = next((k.value for k in call.keywords if k.arg == "size"), call.args[1] if len(call.args) > 1 else None)
        if isinstance(size, ast.Name) and size.id not in env:
            size = self.constants.get(size.id)
        if isinstance(size, ast.Constant) and type(size.value) is int:
            return f"{CHUNK}:{size.value}:{call.lineno}"
        return None

    def _try(self, s: ast.Try | ast.TryStar, env: dict[str, Labels]) -> bool:
        start, body = dict(env), dict(env)
        reached = self.run(s.body, body) and self.run(s.orelse, body)
        outs = [body] if reached else []
        for h in s.handlers:
            at = dict(start)
            _merge(at, [start, body])
            if self.run(h.body, at):
                outs.append(at)
        _merge(env, outs or [body])
        return self.run(s.finalbody, env) and bool(outs)


def _without_chunk(labels: Labels) -> Labels:
    return frozenset(x for x in labels if not x.startswith(CHUNK)) if labels else labels


def _merge(env: dict[str, Labels], outs: list[dict[str, Labels]]) -> None:
    """What may be in each name after branches: a path checked in every branch stays checked."""
    merged: dict[str, Labels] = {}
    for out in outs:
        for path, labels in out.items():
            merged[path] = merged.get(path, NONE) | labels
    env.clear()
    env.update(merged)


def _walk(node: ast.AST) -> Iterator[ast.AST]:
    """The nodes that run with this one: not the bodies of nested functions, lambdas and classes."""
    stack = [node]
    while stack:
        n = stack.pop()
        if n is not node and isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            continue
        yield n
        stack.extend(ast.iter_child_nodes(n))


def _params(fn: FunctionNode) -> list[ast.arg]:
    return [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]


def _param_labels(a: ast.arg, aliases: dict[str, str]) -> Labels:
    name = dotted(a.annotation, aliases) if a.annotation is not None else None
    if name in ("epigram.Context", "epigram.context.Context") or (a.annotation is None and a.arg == "ctx"):
        return frozenset({CTX})
    if name in ("epigram.Job", "epigram.jobs.Job"):
        return frozenset({JOB})
    return NONE


# -- functions of the project -------------------------------------------------------------------------------------
@dataclass(slots=True)
class Function:
    """One function that is not nested in another, with its flow."""

    file: SourceFile
    node: FunctionNode
    aliases: dict[str, str]
    flow: Flow
    handler: bool  # a route handler


def _is_handler(f: SourceFile, node: FunctionNode, top: bool, aliases: dict[str, str]) -> bool:
    from epigram.conventions.routing import HTTP_METHODS, is_route_file

    if not top or not f.rel.startswith("app/routes/") or not is_route_file(Path(f.rel).relative_to("app/routes")):
        return False
    return node.name in HTTP_METHODS or any(
        dotted(d.func if isinstance(d, ast.Call) else d, aliases) in AI_DECORATORS for d in node.decorator_list)


def _class_of(index: ProjectIndex, f: SourceFile, name: str | None) -> ast.ClassDef | None:
    """The class an annotation names, in this file or in another file of the project."""
    if name is None or f.tree is None:
        return None
    module, _, cls = name.rpartition(".")
    tree: ast.Module | None = f.tree
    if module:
        path = module.replace(".", "/")
        other = index.files.get(f"{path}.py") or index.files.get(f"{path}/__init__.py")
        tree = other.tree if other is not None else None
    return next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls), None) if tree else None


def _request_env(index: ProjectIndex, f: SourceFile, fn: FunctionNode, aliases: dict[str, str]) -> dict[str, Labels]:
    """The labels of a handler's request body: every text field, except one with a fixed set of values."""
    env: dict[str, Labels] = {}
    for a in _params(fn):
        name = dotted(a.annotation, aliases) if a.annotation is not None else None
        if name in ("epigram.Chat", "epigram.Generate", "epigram.types.Chat", "epigram.types.Generate"):
            env[a.arg] = frozenset({REQUEST})
            continue
        cls = _class_of(index, f, name)
        if cls is None or not any((dotted(b, {}) or "").endswith("BaseModel") for b in cls.bases):
            continue
        env[a.arg] = frozenset({REQUEST})
        for item in cls.body:
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                kind = ast.unparse(item.annotation)
                limited = item.value is not None and "pattern" in ast.unparse(item.value)
                if limited or not _TEXT_TYPE.search(kind) or _CHECKED_TYPE.search(kind):
                    env[f"{a.arg}.{item.target.id}"] = NONE
    return env


def _module_values(tree: ast.Module, aliases: dict[str, str]) -> tuple[frozenset[str], dict[str, ast.Constant]]:
    """(names of module-level lists, dicts and sets; names of module-level numbers)."""
    shared: set[str] = set()
    constants: dict[str, ast.Constant] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None:
            continue
        for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if not isinstance(t, ast.Name):
                continue
            if isinstance(node.value, ast.List | ast.Dict | ast.Set) or (
                    isinstance(node.value, ast.Call) and dotted(node.value.func, aliases) in CONTAINERS):
                shared.add(t.id)
            elif isinstance(node.value, ast.Constant):
                constants[t.id] = node.value
    return frozenset(shared), constants


def _outer_functions(tree: ast.Module) -> Iterator[tuple[FunctionNode, bool]]:
    """(function, at module level) for every function that is not inside another one."""
    stack: list[tuple[ast.AST, bool]] = [(n, True) for n in reversed(tree.body)]
    while stack:
        node, top = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node, top
        else:
            stack.extend((n, False) for n in reversed(list(ast.iter_child_nodes(node))))


def functions(index: ProjectIndex) -> list[Function]:
    """Every function under app/ with its flow, computed once per run."""
    cached = index.extra.get("flow_functions")
    if cached is not None:
        return cached
    out: list[Function] = []
    for f, tree in index.parsed(index.under("app")):
        if not index.in_scope(f.rel):
            continue
        aliases = import_aliases(tree, f.module)
        shared, constants = _module_values(tree, aliases)
        for node, top in _outer_functions(tree):
            handler = _is_handler(f, node, top, aliases)
            env = {a.arg: _param_labels(a, aliases) for a in _params(node)}
            if handler:
                env.update(_request_env(index, f, node, aliases))
            flow = Flow(aliases, shared, constants=constants)
            flow.run(node.body, env)
            out.append(Function(f, node, aliases, flow, handler))
    index.extra["flow_functions"] = out
    return out


def _once(diags: Iterable[Diagnostic]) -> list[Diagnostic]:
    seen: dict[tuple[str, str | None, int | None], Diagnostic] = {}
    for d in diags:
        seen.setdefault((d.code, d.file, d.line), d)
    return sorted(seen.values(), key=lambda d: (d.file or "", d.line or 0))


def _receiver(node: ast.expr) -> str:
    """``ctx.model`` or ``ctx.models["fast"]`` as written."""
    return ast.unparse(node).replace("'", '"')


# -- F512 one user's text in another user's request ---------------------------------------------------------------
def _shared_name(node: ast.AST, fn: Function, env: dict[str, Labels]) -> str | None:
    """The module variable that ``NAME`` or ``NAME["constant"]`` stands for."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        node = node.value
    if isinstance(node, ast.Name) and SHARED + node.id in fn.flow.labels(node, env):
        return node.id
    return None


def shared_history(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for fn in functions(index):
        if not (fn.handler and fn.flow.shared):
            continue
        # Text that one route stores and another sends can be shared on purpose (documents, examples), so both must
        # happen in the same handler.
        sent: set[str] = set()
        cleared: set[str] = set()  # emptied for each request
        added: list[tuple[str, ast.Call]] = []
        for e in fn.flow.events:
            if e.kind == "call" and fn.flow.model_method(e.node, e.env):
                for arg in [*e.node.args, *(k.value for k in e.node.keywords)]:
                    sent |= {x.removeprefix(SHARED) for x in fn.flow.labels(arg, e.env) if x.startswith(SHARED)}
            elif e.kind == "bare" and isinstance(e.node.func, ast.Attribute):
                name = _shared_name(e.node.func.value, fn, e.env)
                if name is None:
                    continue
                if e.node.func.attr == "clear":
                    cleared.add(name)
                elif e.node.func.attr in ADDERS and any(
                        fn.flow.labels(a, e.env) & {REQUEST, MODEL} for a in e.node.args):
                    added.append((name, e.node))
        out += [Diagnostic.of(
            "F512", f"every caller shares {name}, so one user's messages go into another user's request",
            file=fn.file.rel, line=call.lineno, hint="use req.messages, or store each conversation under its own key",
        ) for name, call in added if name in sent - cleared]
    return _once(out)


# -- F513 a call that never runs ----------------------------------------------------------------------------------
def _never_loaded(fn: Function, name: str) -> bool:
    return not any(
        (isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load))
        or (isinstance(n, ast.Global | ast.Nonlocal) and name in n.names)
        for n in ast.walk(fn.node)
    )


def never_awaited(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for fn in functions(index):
        for e in fn.flow.events:
            if e.kind != "bare" or not isinstance(e.node.func, ast.Attribute):
                continue
            func = e.node.func
            method = fn.flow.model_method(e.node, e.env)
            saves = func.attr == "save" and JOB in fn.flow.labels(func.value, e.env)
            if (method is None and not saves) or (e.name is not None and not _never_loaded(fn, e.name)):
                continue
            call = f"{_receiver(func)}()"
            if saves:
                message = f"{call} is never awaited: no checkpoint is saved, so a retry starts from the beginning"
            elif method == "stream":
                message = f"{call} is never read or returned: the model is never called"
            else:
                message = f"{call} is never awaited: the model is never called"
            hint = "return it, or read it with `async for`" if method == "stream" else f"write `await {call[:-2]}(...)`"
            out.append(Diagnostic.of("F513", message, file=fn.file.rel, line=e.node.lineno, hint=hint))
    return _once(out)


# -- F514 a task nothing keeps --------------------------------------------------------------------------------------
def _starts_task(node: ast.Call, aliases: dict[str, str]) -> bool:
    if dotted(node.func, aliases) in ("asyncio.create_task", "asyncio.ensure_future"):
        return True
    return (isinstance(node.func, ast.Attribute) and node.func.attr == "create_task"
            and isinstance(node.func.value, ast.Call)
            and dotted(node.func.value.func, aliases) in ("asyncio.get_running_loop", "asyncio.get_event_loop"))


def dropped_task(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for fn in functions(index):
        for e in fn.flow.events:
            if e.kind == "bare" and _starts_task(e.node, fn.aliases) and (
                    e.name is None or _never_loaded(fn, e.name)):
                out.append(Diagnostic.of(
                    "F514", "nothing keeps this task: its errors stay hidden, and a restart loses the work",
                    file=fn.file.rel, line=e.node.lineno,
                    hint="put the work in a job under app/jobs/, or keep the task and await it",
                ))
    return _once(out)


# -- F515 request text in a system message --------------------------------------------------------------------------
def request_in_system(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for fn in functions(index):
        if not fn.handler:
            continue
        for e in fn.flow.events:
            if e.kind != "call":
                continue
            given = {k.arg: k.value for k in e.node.keywords}
            role = given.get("role")
            if fn.flow.model_method(e.node, e.env):
                text = given.get("system")
            elif (dotted(e.node.func, fn.aliases) in ("epigram.Message", "epigram.types.Message")
                    and isinstance(role, ast.Constant) and role.value == "system"):
                text = given.get("content")
            else:
                continue
            if text is not None and {REQUEST, MIXED} <= fn.flow.labels(text, e.env):
                out.append(Diagnostic.of(
                    "F515", "request text is part of the system message: a user can replace your instructions",
                    file=fn.file.rel, line=text.lineno,
                    hint='send it as Message(role="user", ...), or allow only fixed values',
                ))
    return _once(out)


# -- F516 a cancellation that stops nothing ---------------------------------------------------------------------------
_CANCELLED = ("BaseException", "asyncio.CancelledError", "asyncio.exceptions.CancelledError")


def _catches_cancel(h: ast.ExceptHandler, aliases: dict[str, str]) -> bool:
    kinds = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    return h.type is None or any(k is not None and dotted(k, aliases) in _CANCELLED for k in kinds)


def _loops(fn: FunctionNode) -> Iterator[tuple[ast.Try, ast.AST | None]]:
    """Every ``try`` of the function with the innermost loop around it."""
    stack: list[tuple[ast.AST, ast.AST | None]] = [(fn, None)]
    while stack:
        node, loop = stack.pop()
        if isinstance(node, ast.Try):
            yield node, loop
        if isinstance(node, ast.For | ast.AsyncFor | ast.While):
            loop = node
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            loop = None
        stack.extend((n, loop) for n in ast.iter_child_nodes(node))


def swallowed_cancel(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for fn in functions(index):
        calls = {id(e.node) for e in fn.flow.events if e.kind == "call" and fn.flow.model_method(e.node, e.env)}
        if not calls:
            continue
        for node, loop in _loops(fn.node):
            if not any(id(n) in calls for s in node.body for n in _walk(s)):
                continue
            h = next((h for h in node.handlers if _catches_cancel(h, fn.aliases)), None)
            if h is None:
                continue
            inside = [n for s in h.body for n in _walk(s)]
            if any(isinstance(n, ast.Raise) for n in inside):
                continue
            calls_again = any(id(n) in calls for n in inside)
            goes_on = loop is not None and not any(isinstance(n, ast.Return | ast.Break) for n in inside) and not any(
                isinstance(n, ast.Attribute) and n.attr == "cancelled" for n in ast.walk(loop))
            if not (calls_again or goes_on):
                continue
            what = f"`except {ast.unparse(h.type)}`" if h.type is not None else "a bare `except:`"
            out.append(Diagnostic.of(
                "F516", f"{what} hides the cancel: the model keeps running after the user stops it",
                file=fn.file.rel, line=h.lineno, hint="catch `Exception` instead, or re-raise asyncio.CancelledError",
            ))
    return _once(out)


# -- F517 one tenant's answer served to another -------------------------------------------------------------------------
def shared_tenant_answer(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for fn in functions(index):
        deco = next((d for d in fn.node.decorator_list if isinstance(d, ast.Call)
                     and dotted(d.func, fn.aliases) == "epigram.cache"), None)
        kw = next((k.value for k in deco.keywords if k.arg == "per_tenant"), None) if deco is not None else None
        if not fn.handler or not (isinstance(kw, ast.Constant) and kw.value is False):
            continue
        for e in fn.flow.events:
            values: list[ast.expr] = []
            if e.kind == "result":
                values = [e.node]
            elif e.kind == "call" and fn.flow.model_method(e.node, e.env):
                values = [*e.node.args, *(k.value for k in e.node.keywords)]
            if any(TENANT in fn.flow.labels(v, e.env) for v in values):
                out.append(Diagnostic.of(
                    "F517", "the answer uses tenant data, but per_tenant=False serves it from the cache to every tenant",
                    file=fn.file.rel, line=kw.lineno, hint="remove per_tenant=False, so each tenant has its own entries",
                ))
                break
    return _once(out)


# -- F518 model output that runs --------------------------------------------------------------------------------------------
_CODE = ("eval", "exec")
_SHELL = ("os.system", "os.popen", "asyncio.create_subprocess_shell", "subprocess.getoutput")
_SUBPROCESS = ("subprocess.run", "subprocess.call", "subprocess.Popen", "subprocess.check_output",
               "subprocess.check_call")
_SQL_METHODS = ("execute", "executemany", "executescript")


def model_output_runs(index: ProjectIndex) -> Iterable[Diagnostic]:
    out = []
    for fn in functions(index):
        for e in fn.flow.events:
            if e.kind != "call" or not e.node.args:
                continue
            labels = fn.flow.labels(e.node.args[0], e.env)
            if MODEL not in labels:
                continue
            name = dotted(e.node.func, fn.aliases)
            shell = any(k.arg == "shell" and isinstance(k.value, ast.Constant) and k.value.value is True
                        for k in e.node.keywords)
            if name in _CODE:
                message, hint = f"model output goes into {name}(): a prompt can run code on your server", (
                    "ask for JSON with guard.output(schema=...) and use its fields")
            elif name in _SHELL or (name in _SUBPROCESS and shell):
                message, hint = f"model output goes into {name}(): a prompt can run commands on your server", (
                    "pass a fixed command and give the text as one argument, without a shell")
            elif SQL in labels and isinstance(e.node.func, ast.Attribute) and e.node.func.attr in _SQL_METHODS:
                message, hint = "model output is part of the SQL text: a prompt can change the query", (
                    'pass it as a parameter: execute("... WHERE city = ?", (city,))')
            else:
                continue
            out.append(Diagnostic.of("F518", message, file=fn.file.rel, line=e.node.lineno, hint=hint))
    return _once(out)


# -- F519 chunks the embedder refuses ------------------------------------------------------------------------------------------
def chunk_too_big(index: ProjectIndex) -> Iterable[Diagnostic]:
    if index.config is None:
        return []
    limit = index.config.policy.max_messages
    out = []
    for fn in functions(index):
        for e in fn.flow.events:
            if e.kind != "call" or fn.flow.model_method(e.node, e.env) != "embed" or not e.node.args:
                continue
            for label in fn.flow.labels(e.node.args[0], e.env):
                if not label.startswith(CHUNK):
                    continue
                _, size, line = label.split(":")
                if int(size) > limit:
                    out.append(Diagnostic.of(
                        "F519", f"chunks of {size} go to embed(), which takes {limit} texts: longer lists always fail",
                        file=fn.file.rel, line=int(line),
                        hint=f"use size={limit} or less, or raise [policy] max_messages in epigram.toml",
                    ))
    return _once(out)


FLOW_RULES = [
    shared_history,
    never_awaited,
    dropped_task,
    request_in_system,
    swallowed_cancel,
    shared_tenant_answer,
    model_output_runs,
    chunk_too_big,
]
