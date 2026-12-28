"""Check stage `models` (`epigram check --full`): F209.

For every `@predict` handler in `app/routes/` whose model (or a model in its fallback chain) is an ONNX model, the
stage loads the model's tensor signature with the embedded engine and compares it with what the handler passes and
reads:

- a dict literal passed to `ctx.model.predict({...})` must name exactly the model's input tensors (an unknown name
  and a missing name are each F209);
- a single value that is clearly not a mapping (a list or tuple literal, a constant, `Tensor.of(...)`) is F209 when
  the model takes more than one input;
- `<prediction>.output["name"]` must name one of the model's output tensors.

Only literal names are checked: a mapping built at runtime is not decidable statically and is left to the runtime
(422 `invalid_request`). Python and `protocol = "http"` models have no tensor signature and are not checked. A model
that cannot be loaded (ONNX Runtime missing: F113 from the config stage; unreadable file) is not checked; when no
model could be loaded the stage is `skipped`.

`onnx_info(root, cfg)` is shared with the `epigram_models` MCP tool.
"""

from __future__ import annotations

import ast
import difflib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from epigram.check.index import ProjectIndex, SourceFile, dotted, import_aliases, walk
from epigram.diagnostics import Diagnostic

PREDICT_NAMES = ("epigram.predict", "epigram.decorators.predict")
_TENSOR_CALLS = ("epigram.Tensor", "epigram.Tensor.of", "epigram.types.Tensor", "epigram.types.Tensor.of")


def onnx_info(root: Path, cfg: Any) -> dict[str, Any]:
    """`{"inputs": [{"name", "dtype", "shape"}], "outputs": [...], "batchable"}` of an ONNX model config, loaded with
    the embedded engine (one thread, no batching) and closed again. `path` is resolved against `root`. Raises
    CoreError (code NotFound with F113 when ONNX Runtime is missing, Backend when the file is not a valid model)."""
    from epigram import _core
    from epigram.errors import CoreError
    from epigram.models.onnx import find_library

    if cfg.path is None:
        exc = CoreError("no path configured")
        exc.code = "Invalid"
        raise exc
    path = cfg.path if Path(cfg.path).is_absolute() else Path(root) / cfg.path
    library = find_library(cfg.onnx_library)
    engine = _core.OnnxEngine.load(str(path), library_path=library, threads=1, max_batch=1, max_wait_us=0)
    try:
        return dict(engine.info())
    finally:
        engine.close()


@dataclass(frozen=True, slots=True)
class PredictHandler:
    file: SourceFile
    node: ast.FunctionDef | ast.AsyncFunctionDef
    model: str


def predict_handlers(index: ProjectIndex) -> list[PredictHandler]:
    """Every handler in `app/routes/` decorated with `@predict("<model>", ...)` (literal model name)."""
    out = []
    for f in index.under("app/routes"):
        if f.tree is None:
            continue
        aliases = import_aliases(f.tree, f.module)
        for node in walk(f.tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                if not isinstance(deco, ast.Call) or dotted(deco.func, aliases) not in PREDICT_NAMES:
                    continue
                arg: ast.expr | None = next((kw.value for kw in deco.keywords if kw.arg == "model"), None)
                if arg is None and deco.args:
                    arg = deco.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    out.append(PredictHandler(f, node, arg.value))
    return out


def _hint(word: str, names: list[str]) -> str:
    close = difflib.get_close_matches(word, names, n=1, cutoff=0.5)
    listed = ", ".join(names) or "none"
    return (f"did you mean {close[0]!r}? " if close else "") + f"the model's tensors: {listed} (see epigram_models)"


def _is_predict_call(node: ast.Call) -> bool:
    f = node.func
    return isinstance(f, ast.Attribute) and f.attr == "predict" and isinstance(f.value, ast.Attribute) and (
        f.value.attr == "model")


def _not_a_mapping(node: ast.expr, aliases: dict[str, str]) -> bool:
    if isinstance(node, (ast.List, ast.Tuple, ast.Constant, ast.ListComp)):
        return True
    return isinstance(node, ast.Call) and dotted(node.func, aliases) in _TENSOR_CALLS


def _check_handler(h: PredictHandler, model: str, info: dict[str, Any], out: list[Diagnostic]) -> None:
    rel = h.file.rel
    aliases = import_aliases(h.file.tree, h.file.module) if h.file.tree is not None else {}
    inputs = [s["name"] for s in info["inputs"]]
    outputs = [s["name"] for s in info["outputs"]]
    where = f"@predict handler {h.node.name}"
    for node in ast.walk(h.node):
        if isinstance(node, ast.Call) and _is_predict_call(node) and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Dict):
                if any(k is None or not (isinstance(k, ast.Constant) and isinstance(k.value, str)) for k in arg.keys):
                    continue  # **spread or computed keys: not decidable
                keys = [k.value for k in arg.keys]  # type: ignore[union-attr]
                for k, key_node in zip(keys, arg.keys, strict=True):
                    if k not in inputs:
                        out.append(Diagnostic.of(
                            "F209", f"{where}: model {model!r} has no input tensor {k!r}", file=rel,
                            line=key_node.lineno if key_node is not None else node.lineno, hint=_hint(k, inputs),
                        ))
                missing = [n for n in inputs if n not in keys]
                if missing:
                    out.append(Diagnostic.of(
                        "F209", f"{where}: model {model!r} also needs input tensor(s) {', '.join(missing)}",
                        file=rel, line=node.lineno, hint=_hint(missing[0], inputs),
                    ))
            elif len(inputs) > 1 and _not_a_mapping(arg, aliases):
                out.append(Diagnostic.of(
                    "F209", f"{where}: model {model!r} takes {len(inputs)} input tensors; pass a mapping of name to "
                            "Tensor", file=rel, line=node.lineno, hint=_hint("", inputs),
                ))
        elif (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "output"
              and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)):
            name = node.slice.value
            if name not in outputs:
                out.append(Diagnostic.of(
                    "F209", f"{where}: model {model!r} has no output tensor {name!r}", file=rel, line=node.lineno,
                    hint=_hint(name, outputs),
                ))


def models_stage(index: ProjectIndex) -> list[Diagnostic]:
    from epigram.check.stages import Skipped
    from epigram.errors import CoreError

    config = index.config
    if config is None:
        return []
    handlers = [h for h in predict_handlers(index) if h.model in config.models]
    infos: dict[str, dict[str, Any] | None] = {}
    out: list[Diagnostic] = []
    for h in handlers:
        chain = [h.model, *config.models[h.model].fallback]
        for name in chain:
            cfg = config.models.get(name)
            if cfg is None or cfg.provider != "onnx":
                continue
            if name not in infos:
                try:
                    infos[name] = onnx_info(index.root, cfg)
                except (CoreError, OSError):
                    infos[name] = None
            info = infos[name]
            if info is not None:
                _check_handler(h, name, info, out)
    if infos and all(v is None for v in infos.values()):
        raise Skipped(out)
    return out
