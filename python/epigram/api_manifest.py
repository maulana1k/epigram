"""Machine-readable manifest of the public epigram API.

Built from ``epigram.__all__``. Committed as ``api_manifest.json`` so a public API change shows up in review.
Regenerate with ``python -m epigram.api_manifest --write``.
"""

from __future__ import annotations

import argparse
import difflib
import importlib
import inspect
import json
from pathlib import Path
from typing import Any

from epigram.diagnostics import Diagnostic

SCHEMA = "epigram.api/1"
MANIFEST_PATH = Path(__file__).with_name("api_manifest.json")

DECORATORS = frozenset({"cache", "chat", "generate", "embed", "predict", "policy", "service", "tool"})
STABILITY = "stable"

# Public submodules: every name in the module's __all__ becomes an entry named "<prefix>.<name>" (for example
# "pii.scan"), with the module's docs page.
SUBMODULES: dict[str, tuple[str, str]] = {
    "pii": ("epigram.pii", "guides/observability.md"),
    "observe": ("epigram.observe", "guides/observability.md"),  # Trace, SpanHandle: reached as ctx.trace
    "byok": ("epigram.byok", "guides/byok.md"),  # KeySource, Secret, SecretMeta, SecretStore
}

_DOCS = {
    "Chat": "api-reference/decorators.md",
    "Generate": "api-reference/decorators.md",
    "EmbedRequest": "api-reference/decorators.md",
    "chat": "api-reference/decorators.md",
    "generate": "api-reference/decorators.md",
    "embed": "api-reference/decorators.md",
    "predict": "api-reference/decorators.md",
    "policy": "api-reference/decorators.md",
    "cache": "api-reference/guard-and-cache.md",
    "guard": "api-reference/guard-and-cache.md",
    "GuardResult": "api-reference/guard-and-cache.md",
    "service": "guides/services.md",
    "Completion": "api-reference/model.md",
    "Delta": "api-reference/model.md",
    "FinishReason": "api-reference/model.md",
    "Message": "api-reference/model.md",
    "Usage": "api-reference/model.md",
    "Prediction": "api-reference/model.md",
    "Tensor": "api-reference/model.md",
    "File": "api-reference/model.md",
    "stream": "api-reference/model.md",
    "Config": "api-reference/configuration.md",
    "Context": "api-reference/context.md",
    "Epigram": "api-reference/epigram-app.md",
    "version": "api-reference/epigram-app.md",
    "ConfigError": "api-reference/errors-and-http.md",
    "EpigramError": "api-reference/errors-and-http.md",
    "HTTPError": "api-reference/errors-and-http.md",
    "StartupError": "api-reference/errors-and-http.md",
}


def _ann(a: Any) -> str:
    if isinstance(a, str):
        return a
    if isinstance(a, type) and a.__module__ == "builtins":
        return a.__qualname__
    return repr(a).replace("typing.", "")


def _param(p: inspect.Parameter) -> str:
    out = p.name
    if p.kind is p.VAR_POSITIONAL:
        out = "*" + out
    elif p.kind is p.VAR_KEYWORD:
        out = "**" + out
    if p.annotation is not p.empty:
        out += f": {_ann(p.annotation)}"
    if p.default is not p.empty:
        out += f" = {p.default!r}"
    return out


def _signature(obj: Any) -> tuple[str | None, inspect.Signature | None]:
    try:
        sig = inspect.signature(obj, eval_str=False)
    except (TypeError, ValueError):
        return None, None
    parts: list[str] = []
    star_done = False
    for i, p in enumerate(sig.parameters.values()):
        if p.kind is p.KEYWORD_ONLY and not star_done:
            parts.append("*")
            star_done = True
        if p.kind is p.VAR_POSITIONAL:
            star_done = True
        parts.append(_param(p))
        nxt = list(sig.parameters.values())[i + 1 : i + 2]
        if p.kind is p.POSITIONAL_ONLY and not (nxt and nxt[0].kind is p.POSITIONAL_ONLY):
            parts.append("/")
    text = f"({', '.join(parts)})"
    if sig.return_annotation is not sig.empty:
        text += f" -> {_ann(sig.return_annotation)}"
    return text, sig


def _one_line(doc: str | None) -> str:
    if not doc:
        return ""
    return inspect.cleandoc(doc).strip().splitlines()[0].strip()


def _own_doc(obj: Any) -> str:
    """First docstring line, ignoring docstrings inherited from a base class (pydantic, Exception)."""
    if inspect.isclass(obj):
        doc = vars(obj).get("__doc__")
        if not doc or doc.startswith(f"{obj.__name__}("):  # dataclass auto-doc
            return ""
        return _one_line(doc)
    return _one_line(inspect.getdoc(obj))


def _members(cls: type) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name, raw in vars(cls).items():
        if name.startswith(("_", "model_")):
            continue
        if isinstance(raw, property):
            out.append({"name": name, "kind": "property", "signature": None, "doc": _one_line(raw.__doc__)})
        elif isinstance(raw, (staticmethod, classmethod)) or inspect.isfunction(raw):
            fn = raw.__func__ if isinstance(raw, (staticmethod, classmethod)) else raw
            sig, _ = _signature(fn)
            out.append({"name": name, "kind": "method", "signature": sig, "doc": _one_line(inspect.getdoc(fn))})
    return sorted(out, key=lambda m: m["name"])


def _options(sig: inspect.Signature) -> list[dict[str, Any]]:
    """Keyword-only parameters, and parameters that may also be passed by keyword (`@predict`'s `model`)."""
    opts = []
    for p in sig.parameters.values():
        if p.kind not in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD):
            continue
        required = p.default is p.empty
        opts.append(
            {
                "name": p.name,
                "type": _ann(p.annotation) if p.annotation is not p.empty else None,
                "default": None if required else repr(p.default),
                "required": required,
            }
        )
    return opts


def _entry(name: str, obj: Any, docs: str | None = None) -> dict[str, Any]:
    if name in DECORATORS:
        kind = "decorator"
    elif inspect.isclass(obj) or type(obj).__name__ == "_LiteralGenericAlias":
        kind = "class"
    else:
        kind = "function"
    sig_text, sig = _signature(obj) if kind != "class" or inspect.isclass(obj) else (None, None)
    if name in ("FinishReason", "guard"):  # a Literal alias; a namespace class that is never instantiated
        sig_text = None
    entry: dict[str, Any] = {
        "name": name,
        "kind": kind,
        "signature": sig_text,
        "doc": _own_doc(obj),
        "stability": STABILITY,
        "docs": docs or _DOCS.get(name),
    }
    if kind == "decorator" and sig is not None:
        entry["options"] = _options(sig)
    if kind == "class" and inspect.isclass(obj):
        entry["members"] = _members(obj)
    return entry


def build() -> dict[str, Any]:
    import epigram

    entries = {n: _entry(n, getattr(epigram, n)) for n in sorted(epigram.__all__)}
    for prefix, (modname, docs) in SUBMODULES.items():
        mod = importlib.import_module(modname)
        for n in sorted(mod.__all__):
            entries[f"{prefix}.{n}"] = _entry(f"{prefix}.{n}", getattr(mod, n), docs)
    return {"schema": SCHEMA, "symbols": dict(sorted(entries.items()))}


def render(manifest: dict[str, Any]) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def load() -> dict[str, Any]:
    """The committed manifest."""
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def lookup(symbol: str, manifest: dict[str, Any] | None = None) -> dict[str, Any] | Diagnostic:
    """Entry for `symbol` (dotted `Class.member` supported), or an F401 diagnostic with a "did you mean" hint."""
    manifest = manifest if manifest is not None else build()
    symbols = manifest["symbols"]
    if symbol in symbols:  # a top-level name or a submodule entry such as "pii.scan"
        return symbols[symbol]
    head, _, rest = symbol.partition(".")
    entry = symbols.get(head)
    if entry is not None and not rest:
        return entry
    if entry is not None:
        for m in entry.get("members", []):
            if m["name"] == rest:
                return {**m, "name": symbol, "stability": entry["stability"], "docs": entry["docs"]}
        candidates = [f"{head}.{m['name']}" for m in entry.get("members", [])]
    else:
        candidates = sorted(symbols) + [f"{n}.{m['name']}" for n, e in symbols.items() for m in e.get("members", [])]
    close = difflib.get_close_matches(symbol, candidates, n=3, cutoff=0.6)
    hint = f"did you mean {', '.join(repr(c) for c in close)}?" if close else "run `epigram api` to list every public name."
    return Diagnostic.of("F401", f"epigram has no public name {symbol!r}", hint=hint)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m epigram.api_manifest")
    ap.add_argument("--write", action="store_true", help="regenerate python/epigram/api_manifest.json")
    args = ap.parse_args(argv)
    text = render(build())
    if args.write:
        MANIFEST_PATH.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
