"""`epigram generate route <path> [--kind chat|plain] [--dry-run]`, `epigram generate predict <path> [--model <name>]
[--dry-run]`, `epigram generate job <name> [--dry-run]`, `epigram generate service <Name> [--dry-run]` and
`epigram generate guard <name> [--dry-run]`, `epigram generate tool <name> [--dry-run]`, `epigram generate port <name> [--dry-run]` and
`epigram generate adapter <port> <name> [--dry-run]` (decision A21), `epigram generate prompt <name> [--dry-run]` and
`epigram generate eval <suite> [--dry-run]`.

The `plan_*` functions compute the file to write without touching the disk; the CLI writes it, `--dry-run`
and the `epigram_generate` MCP tool can print it instead.
"""

from __future__ import annotations

import argparse
import ast
import json
import keyword
import re
from pathlib import Path
from typing import Any

from epigram.cli._common import EXIT_USAGE, CliError, emit, root_of, snake_case
from epigram.errors import ConfigError

_SEGMENT = re.compile(r"^(\[[A-Za-z_][A-Za-z0-9_]*\]|[A-Za-z0-9][A-Za-z0-9_-]*)$")
_CLASS = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("generate", parents=[common],
                       help="add a route, job, tool, service, guard, port, adapter, prompt or eval file from a template")
    kinds = p.add_subparsers(dest="what", required=True, metavar="{route,predict,job,tool,service,guard,port,adapter,prompt,eval}")
    r = kinds.add_parser("route", parents=[common], help="app/routes/<path>.py")
    r.add_argument("path", help="URL path, for example chat/support or orders/[order_id]")
    r.add_argument("--kind", choices=("chat", "plain"), default="chat", help="route kind (default: chat)")
    r.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    r.set_defaults(func=run_route)
    pr = kinds.add_parser("predict", parents=[common], help="app/routes/<path>.py with a typed @predict route")
    pr.add_argument("path", help="URL path, for example classify or scores/[kind]")
    pr.add_argument("--model", help="an onnx, python or protocol = \"http\" model (default: the first one in epigram.toml)")
    pr.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    pr.set_defaults(func=run_predict)
    j = kinds.add_parser("job", parents=[common], help="app/jobs/<name>.py with a resumable @job")
    j.add_argument("name", help="job name, for example embed-docs (letters, digits, '-' and '_'; starts with a letter)")
    j.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    j.set_defaults(func=run_job)
    t = kinds.add_parser("tool", parents=[common], help="app/tools/<name>.py with a @tool a model may call")
    t.add_argument("name", help="tool name, for example find-order (letters, digits, '-' and '_'; starts with a letter)")
    t.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    t.set_defaults(func=run_tool)
    s = kinds.add_parser("service", parents=[common], help="app/services/<snake_name>.py")
    s.add_argument("name", help="class name, for example KnowledgeBase")
    s.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    s.set_defaults(func=run_service)
    g = kinds.add_parser("guard", parents=[common], help="app/guards/<name>.py with a custom guard")
    g.add_argument("name", help="guard name, for example no-competitors (letters, digits, '-' and '_'; starts with a "
                                "letter)")
    g.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    g.set_defaults(func=run_guard)
    po = kinds.add_parser("port", parents=[common],
                          help="app/ports/<name>.py, an in-memory fake in app/adapters/<name>/fake.py and its "
                               "[adapters] entry in epigram.toml")
    po.add_argument("name", help="port name, for example payments (lowercase letters, digits and '_'; starts with a "
                                 "letter)")
    po.add_argument("--dry-run", action="store_true", help="show the files that would be written; write nothing")
    po.set_defaults(func=run_port)
    ad = kinds.add_parser("adapter", parents=[common], help="app/adapters/<port>/<name>.py for an existing port")
    ad.add_argument("port", help="an existing port in app/ports/, for example payments")
    ad.add_argument("name", help="adapter name, for example stripe (lowercase letters, digits and '_'; starts with a "
                                 "letter)")
    ad.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    ad.set_defaults(func=run_adapter)
    pm = kinds.add_parser("prompt", parents=[common],
                          help="the next version of a prompt: prompts/<name>.v<N>.md (never an existing file)")
    pm.add_argument("name", help="prompt name, for example support (lowercase letters, digits, '_' and '-')")
    pm.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    pm.set_defaults(func=run_prompt)
    ev = kinds.add_parser("eval", parents=[common],
                          help="evals/<suite>.toml for the prompt, or else the route, named like the suite")
    ev.add_argument("suite", help="suite name, for example support (lowercase letters, digits, '_' and '-')")
    ev.add_argument("--dry-run", action="store_true", help="show the file that would be written; write nothing")
    ev.set_defaults(func=run_eval)


def _template(name: str) -> str:
    from importlib import resources

    return resources.files("epigram").joinpath("templates", "generate", name).read_text(encoding="utf-8")


def _check_free(path: Path) -> None:
    if path.exists():
        raise CliError(f"{path} already exists; refusing to overwrite")


def _write_new(path: Path, text: str) -> None:
    _check_free(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _first_model(root: Path) -> str:
    from epigram.config import load_config

    try:
        models = list(load_config(root).models)
    except ConfigError:
        models = []
    return models[0] if models else "fast"


def _segments(route_path: str) -> tuple[str, list[str], list[str]]:
    """`(relative path, segments, parameter names)` of a route path. Raises `CliError` on a bad path."""
    rel = route_path.strip("/")
    segments = rel.split("/") if rel else []
    if not segments or not all(_SEGMENT.match(s) for s in segments):
        raise CliError(
            f"invalid route path {route_path!r}: use letters, digits, '-' and '_' per segment, [param] for parameters",
            EXIT_USAGE,
        )
    names = [seg[1:-1] for seg in segments if seg.startswith("[")]
    if len(set(names)) != len(names):
        raise CliError(f"invalid route path {route_path!r}: repeated parameter name", EXIT_USAGE)
    return rel, segments, names


def plan_route(root: Path, route_path: str, kind: str = "chat") -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new route file. Raises `CliError` on a bad path. Writes nothing."""
    rel, segments, names = _segments(route_path)
    params = ", ".join(f"{n}: str" for n in names)
    more = "".join(f", {n}: str" for n in names)
    keep, drop = f"@{kind}:", "@plain:" if kind == "chat" else "@chat:"
    lines = [
        ln.removeprefix(keep)
        for ln in _template("route.py.tmpl").replace("{{model}}", _first_model(root))
        .replace("{{params}}", params)
        .replace("{{more}}", more)
        .splitlines()
        if not ln.startswith(drop)
    ]
    target = root / "app" / "routes" / Path(*segments[:-1]) / f"{segments[-1]}.py"
    method = "POST" if kind == "chat" else "GET"
    url = "/" + rel.replace("[", "{").replace("]", "}")
    data = {"file": target.relative_to(root).as_posix(), "method": method, "path": url, "kind": kind}
    return target, "\n".join(lines).rstrip("\n") + "\n", data


_PY_TYPES = {"float32": "float", "int64": "int", "int32": "int", "bool": "bool"}


def _field(name: str, taken: set[str]) -> str:
    """A pydantic field name for a tensor name (`input.1` becomes `input_1`)."""
    base = re.sub(r"\W", "_", name).strip("_") or "x"
    if base[0].isdigit():
        base = "t_" + base
    field, n = base, 2
    while field in taken:
        field, n = f"{base}_{n}", n + 1
    taken.add(field)
    return field


def _tensor_type(spec: dict) -> str:
    """Python type of one item of a tensor: its shape without the batch dimension, as nested lists."""
    t = _PY_TYPES[spec["dtype"]]
    for _ in spec["shape"][1:]:
        t = f"list[{t}]"
    return t


def _onnx_parts(info: dict) -> dict[str, str]:
    """Input and output fields named after the model's tensors, and a body that passes every input tensor by name."""
    taken: set[str] = set()
    ins = [(s, _field(s["name"], taken)) for s in info["inputs"]]
    taken = set()
    outs = [(s, _field(s["name"], taken)) for s in info["outputs"]]
    in_fields = "\n".join(f"    {f}: {_tensor_type(s)}  # tensor {s['name']!r}, shape {s['shape']}" for s, f in ins)
    out_fields = "\n".join(f"    {f}: {_tensor_type(s)}  # tensor {s['name']!r}" for s, f in outs)
    q = json.dumps
    args = "".join(f"        {q(s['name'])}: Tensor.of([req.{f}], dtype={q(s['dtype'])}),\n" for s, f in ins)
    rets = "".join(f"        {f}=pred.output[{q(s['name'])}].tolist()[0],\n" for s, f in outs)
    body = f"    pred = await ctx.model.predict({{\n{args}    }})\n    return {{{{cls}}}}Out(\n{rets}    )"
    return {"imports": "Tensor, ", "in_fields": in_fields, "out_fields": out_fields, "body": body}


_GENERIC = {
    "imports": "",
    "in_fields": "    # The model's input: replace with your fields.\n    text: str",
    "out_fields": "    # The model's output: replace with your fields.\n    label: str",
    "body": "    pred = await ctx.model.predict(req.model_dump())\n    return {{cls}}Out.model_validate(pred.output)",
}


def _predict_model(root: Path, model: str | None) -> tuple[str, str, Any]:
    """`(model name, kind, ModelConfig)` for `epigram generate predict`: `model`, or the first non-LLM model."""
    from epigram.check.stages import is_llm
    from epigram.config import load_config

    try:
        config = load_config(root)
    except ConfigError as exc:
        raise CliError(f"epigram.toml is not valid; fix it first ({exc})") from exc
    task = [n for n in config.models if not is_llm(config, n)]
    if model is None:
        if not task:
            raise CliError("epigram.toml has no onnx, python or protocol = \"http\" model; add one first (see "
                           "`epigram docs read guides/any-model`)", EXIT_USAGE)
        model = task[0]
    if model not in config.models:
        raise CliError(f"no model {model!r} in epigram.toml; task models: {', '.join(task) or 'none'}", EXIT_USAGE)
    if model not in task:
        raise CliError(f"F404: model {model!r} is a language model; @predict needs an onnx, python or "
                       "protocol = \"http\" model (use `epigram generate route` for @chat)", EXIT_USAGE)
    cfg = config.models[model]
    kind = cfg.provider if cfg.provider in ("onnx", "python") else "http"
    return model, kind, cfg


def plan_predict(root: Path, route_path: str, model: str | None = None) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new `@predict` route. For an ONNX model the input and output fields and
    the call are built from the model's tensor signature (loaded briefly with the embedded engine); for python and
    `protocol = "http"` models they are placeholders to replace. Raises `CliError`. Writes nothing."""
    rel, segments, names = _segments(route_path)
    model, kind, cfg = _predict_model(root, model)
    if kind == "onnx":
        from epigram.check.models_stage import onnx_info
        from epigram.errors import CoreError

        try:
            parts = _onnx_parts(onnx_info(root, cfg))
        except (CoreError, OSError) as exc:
            raise CliError(f"cannot read the tensors of onnx model {model!r}: {exc}") from exc
    else:
        parts = _GENERIC
    words = [w for seg in segments if not seg.startswith("[") for w in re.split(r"[-_]", seg) if w]
    cls = "".join(w[:1].upper() + w[1:] for w in words[-2:]) or "Predict"
    text = _template("predict.py.tmpl")
    for key, value in parts.items():
        text = text.replace("{{" + key + "}}", value)
    text = (text.replace("{{cls}}", cls).replace("{{model}}", model)
            .replace("{{more}}", "".join(f", {n}: str" for n in names)))
    target = root / "app" / "routes" / Path(*segments[:-1]) / f"{segments[-1]}.py"
    url = "/" + rel.replace("[", "{").replace("]", "}")
    data = {"file": target.relative_to(root).as_posix(), "method": "POST", "path": url, "kind": "predict",
            "model": model, "model_kind": kind}
    return target, text.rstrip("\n") + "\n", data


_JOB_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def plan_job(root: Path, name: str) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new job file: a typed payload, `@job(name)` and a handler that loops over
    `job.chunks` (checkpointed, resumable). Raises `CliError` on a bad or already used name. Writes nothing."""
    if not _JOB_NAME.match(name):
        raise CliError(f"invalid job name {name!r}: use letters, digits, '-' and '_' (at most 64), starting with a "
                       "letter, for example embed-docs", EXIT_USAGE)
    module = re.sub(r"[-]+", "_", snake_case(name)).strip("_")
    words = [w for w in re.split(r"[-_]", name) if w]
    cls = "".join(w[:1].upper() + w[1:] for w in words)
    jobs_dir = root / "app" / "jobs"
    used = re.compile(r"@job\(\s*[\"']" + re.escape(name) + r"[\"']")
    for file in sorted(jobs_dir.rglob("*.py")) if jobs_dir.is_dir() else []:
        if used.search(file.read_text(encoding="utf-8", errors="replace")):
            raise CliError(f"a job named {name!r} already exists in {file.relative_to(root).as_posix()} (F206)")
    text = (_template("job.py.tmpl").replace("{{name}}", name).replace("{{cls}}", cls).replace("{{func}}", module))
    target = jobs_dir / f"{module}.py"
    data = {"file": target.relative_to(root).as_posix(), "method": "POST", "path": f"/jobs/{name}", "kind": "job",
            "job": name}
    return target, text.rstrip("\n") + "\n", data


def plan_service(root: Path, name: str) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new service file. Raises `CliError` on a bad name. Writes nothing."""
    if not _CLASS.match(name):
        raise CliError(f"invalid service name {name!r}: use a class name such as KnowledgeBase", EXIT_USAGE)
    target = root / "app" / "services" / f"{snake_case(name)}.py"
    text = _template("service.py.tmpl").replace("{{name}}", name)
    return target, text, {"file": target.relative_to(root).as_posix(), "class": name}


def plan_guard(root: Path, name: str) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new custom guard: `app/guards/<name>.py` with one `async (text, ctx)`
    function of the same name. Raises `CliError` on a bad name. Writes nothing."""
    func = re.sub(r"-+", "_", snake_case(name)).strip("_") if _JOB_NAME.match(name) else ""
    if not func or keyword.iskeyword(func):
        raise CliError(f"invalid guard name {name!r}: use letters, digits, '-' and '_' (at most 64), starting with a "
                       "letter, and not a Python keyword, for example no-competitors", EXIT_USAGE)
    target = root / "app" / "guards" / f"{func}.py"
    text = _template("guard.py.tmpl").replace("{{func}}", func)
    data = {"file": target.relative_to(root).as_posix(), "function": func}
    return target, text.rstrip("\n") + "\n", data


def plan_tool(root: Path, name: str) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new tool file: `app/tools/<name>.py` with one `@tool` function of the same
    name. Raises `CliError` on a bad or already used name. Writes nothing."""
    func = re.sub(r"-+", "_", snake_case(name)).strip("_") if _JOB_NAME.match(name) else ""
    if not func or len(func) > 64 or keyword.iskeyword(func):
        raise CliError(f"invalid tool name {name!r}: use letters, digits, '-' and '_' (at most 64), starting with a "
                       "letter, and not a Python keyword, for example find-order", EXIT_USAGE)
    tools_dir = root / "app" / "tools"
    target = tools_dir / f"{func}.py"
    used = re.compile(r"^@tool\b[^\n]*\n(?:@[^\n]*\n)*async def " + func + r"\(", re.MULTILINE)
    for file in sorted(tools_dir.rglob("*.py")) if tools_dir.is_dir() else []:
        if file != target and used.search(file.read_text(encoding="utf-8", errors="replace")):
            raise CliError(f"a tool named {func!r} already exists in {file.relative_to(root).as_posix()} (F215)")
    text = _template("tool.py.tmpl").replace("{{func}}", func)
    data = {"file": target.relative_to(root).as_posix(), "function": func}
    return target, text.rstrip("\n") + "\n", data


def run_tool(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_tool(root, args.name)
    return _finish(args, "generate tool", target, text, data, data["file"])


def run_guard(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_guard(root, args.name)
    return _finish(args, "generate guard", target, text, data, data["file"])


def _finish(args: argparse.Namespace, command: str, target: Path, text: str, data: dict, human: str) -> int:
    dry = bool(getattr(args, "dry_run", False))
    _check_free(target)  # a dry run reports the same refusal the real run would
    if not dry:
        _write_new(target, text)
    data = {**data, "dry_run": dry, "files": [{"path": data["file"], "content": text}]}
    verb = "Would create" if dry else "Created"
    return emit(args, command=command, ok=True, data=data, human=lambda: print(f"{verb} {human}"))


def run_route(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_route(root, args.path, args.kind)
    return _finish(args, "generate route", target, text, data, f"{data['file']}  ({data['method']} {data['path']})")


def run_predict(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_predict(root, args.path, args.model)
    return _finish(args, "generate predict", target, text, data,
                   f"{data['file']}  ({data['method']} {data['path']}, model {data['model']})")


def run_job(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_job(root, args.name)
    return _finish(args, "generate job", target, text, data, f"{data['file']}  ({data['method']} {data['path']})")


def run_service(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_service(root, args.name)
    return _finish(args, "generate service", target, text, data, data["file"])


# -- ports and adapters (decision A21) ----------------------------------------------------------------------------
FAKE_ADAPTER = "fake"
_ADAPTERS_HEADER = re.compile(r"^\[adapters\][ \t]*(#.*)?$", re.MULTILINE)


def _module_name(kind: str, name: str, example: str) -> str:
    from epigram.config import ADAPTER_NAME

    if not ADAPTER_NAME.match(name) or keyword.iskeyword(name):
        raise CliError(f"invalid {kind} name {name!r}: use lowercase letters, digits and '_', starting with a letter, "
                       f"and not a Python keyword, for example {example}", EXIT_USAGE)
    return name


def _camel(name: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in name.split("_") if w)


def _with_adapter_entry(root: Path, port: str, impl: str) -> str:
    """epigram.toml's text with `<port> = "<impl>"` under `[adapters]` (the table is added at the end when missing).
    Raises `CliError` when there is no epigram.toml or it already sets the port."""
    import tomllib

    path = root / "epigram.toml"
    try:
        text = path.read_text(encoding="utf-8")
        current = tomllib.loads(text)
    except FileNotFoundError:
        raise CliError(f"no epigram.toml in {root}; run this in an epigram project") from None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CliError(f"epigram.toml cannot be read; fix it first ({exc})") from exc
    adapters = current.get("adapters")
    if isinstance(adapters, dict) and port in adapters:
        raise CliError(f"epigram.toml already sets [adapters] {port} = {adapters[port]!r}; refusing to change it")
    entry = f'{port} = "{impl}"\n'
    header = _ADAPTERS_HEADER.search(text)
    if header is not None:
        at = header.end() + 1 if header.end() < len(text) else len(text)
        new = text[:at] + ("" if text[:at].endswith("\n") else "\n") + entry + text[at:]
    else:
        new = text + ("" if text.endswith("\n") or not text else "\n") + "\n[adapters]\n" + entry
    try:
        assert tomllib.loads(new)["adapters"][port] == impl
    except (tomllib.TOMLDecodeError, KeyError, AssertionError, TypeError):
        raise CliError("cannot add the [adapters] entry to epigram.toml (an inline or dotted adapters table?); add "
                       f'`{entry.strip()}` under [adapters] by hand') from None
    return new


def plan_port(root: Path, name: str) -> tuple[list[tuple[Path, str]], str, dict]:
    """`(new files, new epigram.toml text, data)` for a new port: the Protocol in `app/ports/<name>.py`, an in-memory
    fake in `app/adapters/<name>/fake.py`, and `[adapters] <name> = "fake"` in epigram.toml. Raises `CliError`.
    Writes nothing."""
    port = _module_name("port", name, "payments")
    cls = _camel(port)
    files = [
        (root / "app" / "ports" / f"{port}.py",
         _template("port.py.tmpl").replace("{{port}}", port).replace("{{cls}}", cls)),
        (root / "app" / "adapters" / port / f"{FAKE_ADAPTER}.py",
         _template("fake_adapter.py.tmpl").replace("{{port}}", port).replace("{{cls}}", cls)),
    ]
    for target, _ in files:
        _check_free(target)
    toml = _with_adapter_entry(root, port, FAKE_ADAPTER)
    data = {
        "port": port, "class": cls,
        "file": files[0][0].relative_to(root).as_posix(),
        "adapter_file": files[1][0].relative_to(root).as_posix(),
        "config": {"file": "epigram.toml", "table": "adapters", "key": port, "value": FAKE_ADAPTER},
    }
    return [(t, x.rstrip("\n") + "\n") for t, x in files], toml, data


def _port_methods(source: str) -> tuple[str, list[str]] | None:
    """`(Protocol class name, method stubs)` of the first Protocol class in a port module, or None."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and any(
                (isinstance(b, ast.Name) and b.id == "Protocol") or (isinstance(b, ast.Attribute) and b.attr == "Protocol")
                for b in node.bases):
            stubs = []
            for fn in node.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and not fn.name.startswith("_"):
                    head = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
                    ret = f" -> {ast.unparse(fn.returns)}" if fn.returns is not None else ""
                    stubs.append(f"    {head} {fn.name}({ast.unparse(fn.args)}){ret}:\n"
                                 f'        raise NotImplementedError("{fn.name}")\n')
            return node.name, stubs
    return None


def plan_adapter(root: Path, port: str, name: str) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new adapter `app/adapters/<port>/<name>.py`: a `@service` class with a
    stub for every method of the port's Protocol. epigram.toml is not changed. Raises `CliError`. Writes nothing."""
    port = _module_name("port", port, "payments")
    impl = _module_name("adapter", name, "stripe")
    port_file = root / "app" / "ports" / f"{port}.py"
    try:
        found = _port_methods(port_file.read_text(encoding="utf-8"))
    except OSError:
        raise CliError(f"no port {port!r}: app/ports/{port}.py does not exist (create it with "
                       f"`epigram generate port {port}`)", EXIT_USAGE) from None
    if found is None:
        raise CliError(f"app/ports/{port}.py defines no Protocol class", EXIT_USAGE)
    protocol, stubs = found
    cls = _camel(impl) + protocol
    methods = "\n".join(stubs) if stubs else "    pass\n"
    text = (_template("adapter.py.tmpl").replace("{{cls}}", cls).replace("{{port}}", port).replace("{{impl}}", impl)
            .replace("{{methods}}", "\n" + methods))
    target = root / "app" / "adapters" / port / f"{impl}.py"
    data = {"file": target.relative_to(root).as_posix(), "port": port, "adapter": impl, "class": cls}
    return target, text.rstrip("\n") + "\n", data


def run_port(args: argparse.Namespace) -> int:
    root = root_of(args)
    files, toml, data = plan_port(root, args.name)
    dry = bool(args.dry_run)
    if not dry:
        for target, text in files:
            _write_new(target, text)
        (root / "epigram.toml").write_text(toml, encoding="utf-8")
    entry = f'[adapters] {data["port"]} = "{FAKE_ADAPTER}"'
    data = {**data, "dry_run": dry,
            "files": [{"path": t.relative_to(root).as_posix(), "content": x} for t, x in files]}

    def human() -> None:
        verb = "Would create" if dry else "Created"
        for f in data["files"]:
            print(f"{verb} {f['path']}")
        print(f"{'Would set' if dry else 'Set'} {entry} in epigram.toml")

    return emit(args, command="generate port", ok=True, data=data, human=human)


def run_adapter(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_adapter(root, args.port, args.name)
    hint = f'  (pick it with [adapters] {data["port"]} = "{data["adapter"]}" in epigram.toml)'
    return _finish(args, "generate adapter", target, text, data, data["file"] + hint)


# -- prompts and eval suites --------------------------------------------------------------------------------------
_DATA_NAME = re.compile(r"^[a-z0-9_-]{1,64}$")
_PROMPT_VERSION = re.compile(r"^v([1-9][0-9]*)$")


def _data_name(kind: str, name: str) -> str:
    if not _DATA_NAME.match(name):
        raise CliError(f"invalid {kind} name {name!r}: use [a-z0-9_-], at most 64 characters, for example support",
                       EXIT_USAGE)
    return name


def _prompt_versions(root: Path, name: str) -> dict[int, Path]:
    out: dict[int, Path] = {}
    for path in (root / "prompts").glob(f"{name}.*.md"):
        m = _PROMPT_VERSION.match(path.name[len(name) + 1:-len(".md")])
        if m:
            out[int(m.group(1))] = path
    return out


def plan_prompt(root: Path, name: str) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for the next version of a prompt: a copy of the highest version, or the
    template for a new prompt. An existing version is never changed (F211). Raises `CliError`. Writes nothing."""
    name = _data_name("prompt", name)
    versions = _prompt_versions(root, name)
    latest = max(versions, default=0)
    target = root / "prompts" / f"{name}.v{latest + 1}.md"
    if latest:
        try:
            text = versions[latest].read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CliError(f"cannot copy {versions[latest].name}: {exc}") from exc
    else:
        text = _template("prompt.md.tmpl")
    data = {
        "file": target.relative_to(root).as_posix(), "name": name, "version": f"v{latest + 1}",
        "ref": f"{name}@v{latest + 1}",
        "copied_from": versions[latest].relative_to(root).as_posix() if latest else None,
    }
    return target, text, data


def _suite_route(root: Path, name: str) -> str | None:
    """`/<name>` when `app/routes/<name>.py` holds an `@chat` or `@generate` route."""
    try:
        tree = ast.parse((root / "app" / "routes" / f"{name}.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "post":
            for deco in node.decorator_list:
                func = deco.func if isinstance(deco, ast.Call) else deco
                if isinstance(func, ast.Name) and func.id in ("chat", "generate"):
                    return f"/{name}"
    return None


def _llm_model(root: Path) -> str:
    from epigram.check.stages import is_llm
    from epigram.config import load_config

    try:
        config = load_config(root)
    except ConfigError as exc:
        raise CliError(f"epigram.toml is not valid; fix it first ({exc})") from exc
    for name, cfg in config.models.items():
        if is_llm(config, name) and not cfg.embedding:
            return name
    raise CliError("epigram.toml has no language model; add one first")


def plan_eval(root: Path, suite: str) -> tuple[Path, str, dict]:
    """`(target file, its text, data)` for a new eval suite with one example case. It targets the prompt named like
    the suite (with its variables), else the chat or generate route `/<suite>`. Raises `CliError`. Writes nothing."""
    from epigram.conventions.prompts import load_prompt
    from epigram.errors import StartupError

    suite = _data_name("suite", suite)
    target = root / "evals" / f"{suite}.toml"
    versions = _prompt_versions(root, suite)
    values = {"{{suite}}": suite}
    if versions:
        try:
            prompt = load_prompt(versions[max(versions)], root)
        except StartupError as exc:
            raise CliError(f"F210: {exc}") from exc
        keep, drop = "@prompt:", "@route:"
        values["{{vars}}"] = ", ".join(f'{v} = "<{v}>"' for v in prompt.variables)
        values["{{model}}"] = _llm_model(root)
        goal = {"prompt": suite}
    else:
        route = _suite_route(root, suite)
        if route is None:
            raise CliError(f"no prompt {suite!r} in prompts/ and no chat or generate route in "
                           f"app/routes/{suite}.py; create the prompt first with `epigram generate prompt {suite}`",
                           EXIT_USAGE)
        keep, drop = "@route:", "@prompt:"
        values["{{route}}"] = route
        goal = {"route": route}
    text = "\n".join(ln.removeprefix(keep) for ln in _template("eval.toml.tmpl").splitlines()
                     if not ln.startswith(drop))
    for key, value in values.items():
        text = text.replace(key, value)
    data = {"file": target.relative_to(root).as_posix(), "suite": suite, "target": goal}
    return target, text.rstrip("\n") + "\n", data


def run_prompt(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_prompt(root, args.name)
    return _finish(args, "generate prompt", target, text, data, f"{data['file']}  ({data['ref']})")


def run_eval(args: argparse.Namespace) -> int:
    root = root_of(args)
    target, text, data = plan_eval(root, args.suite)
    return _finish(args, "generate eval", target, text, data, data["file"])
