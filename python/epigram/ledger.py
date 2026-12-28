"""Risk ledger (decision A9): what a project owns instead of letting epigram manage it.

Entries are computed at check time and never hand-edited: ``{"kind", "where", "bypasses", "since"}``. `epigram check`
writes them to ``.epigram/ledger.json`` (sorted, so a review diff shows exactly what changed) and reports one F701 per
entry. ``since`` is the epigram version in which the entry was first seen; it is kept from the previous file.

Kinds:
- ``add_route``: a ``.add_route(...)`` call under ``app/`` (a route that file-based discovery does not see).
- ``custom_provider``: a ``[providers.<name>]`` table in epigram.toml whose name is not a built-in provider. epigram
  resolves it to its OpenAI-compatible client (models/registry.py); there is no mechanism for provider classes
  defined in ``app/``.
- ``unsafe_option``: an ``unsafe_*`` opt-out on a route (``epigram.runtime.policy.opt_outs``).
- ``disabled_rule``: a ``[check]`` entry that disables a diagnostic code or changes its severity.
- ``ejected_file``: a managed agent file or block (listed in ``.epigram/agent.lock``) that was edited by hand, or that
  has a ``.epigram-new`` file next to it.
- ``shared_cache``: ``@cache(..., per_tenant=False)`` on a route under ``app/`` (F804): one tenant's cached answer
  can be served to another.
- ``python_model``: a ``provider = "python"`` model: epigram runs the project's class (``entry``, usually in
  ``app/ml/``) in a worker, but what it computes and how fast is the project's code, not an epigram engine.
- ``text_export``: ``[observe.otlp] include_text = true`` with an endpoint set, or a hosted ``[guard.classifier]`` model
  (F805): prompt and output text leaves the process.
- ``custom_guard``: a ``@guard.custom(fn)`` on a route under ``app/``: the check is the project's code.
- ``guard_weakened``: a ``[guard]`` value or a guard decorator option that is weaker than the default: a check that is
  off, any host allowed for images or links, a classifier that fails open (F806, F807), or observe mode in a profile
  other than ``dev`` (F808).
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from epigram._version import __version__

if TYPE_CHECKING:  # pragma: no cover
    from epigram.check.index import ProjectIndex
    from epigram.config import Config

LEDGER_PATH = ".epigram/ledger.json"
SCHEMA = "epigram.ledger/1"
KINDS = ("add_route", "custom_provider", "unsafe_option", "disabled_rule", "ejected_file", "shared_cache", "text_export",
         "python_model", "custom_guard", "guard_weakened")


def _add_route_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    from epigram.check.index import walk

    out = []
    for f, tree in index.parsed(index.under("app")):
        funcs = {n.name: n for n in walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
        for node in walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_route"):
                continue
            bypasses = ["file-based route discovery"]
            handler = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "handler"), None)
            fn = funcs.get(handler.id) if isinstance(handler, ast.Name) else None
            if fn is not None:
                a = fn.args
                params = [*a.posonlyargs, *a.args, *a.kwonlyargs]
                if fn.returns is None or any(p.annotation is None for p in params):
                    bypasses.append("OpenAPI typing (handler has unannotated parameters or return)")
            out.append({"kind": "add_route", "where": f"{f.rel}:{node.lineno}", "bypasses": bypasses})
    return out


def _custom_provider_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    from epigram.config import BUILTIN_PROVIDERS

    toml = index.toml
    providers = toml.get("providers") if isinstance(toml, dict) else None
    if not isinstance(providers, dict):
        return []
    out = []
    for name in providers:
        if name in BUILTIN_PROVIDERS:
            continue
        line = index.line_of(f"[providers.{name}]") or index.line_of("[providers]")
        out.append({
            "kind": "custom_provider", "where": f"epigram.toml:{line or 1}",
            "bypasses": [f"built-in provider clients (providers.{name} is served by the generic OpenAI-compatible client)"],
        })
    return out


def _unsafe_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    from epigram.runtime.policy import opt_outs

    out = []
    for r in opt_outs(index.extra.get("routes") or []):
        try:
            rel = Path(r.file).resolve().relative_to(index.root).as_posix()
        except (ValueError, OSError):
            rel = str(r.file)
        out.append({"kind": "unsafe_option", "where": f"{rel}:{r.line or 1}", "bypasses": [r.bypasses]})
    return out


def _disabled_rule_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    from epigram.diagnostics import CODES

    cfg = getattr(index.config, "check", None)
    if cfg is None:
        return []
    out = []
    for code in cfg.disable:
        out.append({"kind": "disabled_rule", "where": f"epigram.toml:{index.line_of('disable') or 1}",
                    "bypasses": [f"{code} ({CODES[code].title}) is not reported"]})
    for code, severity in cfg.severity.items():
        out.append({"kind": "disabled_rule", "where": f"epigram.toml:{index.line_of('severity') or 1}",
                    "bypasses": [f"{code} ({CODES[code].title}) reported as {severity}, default {CODES[code].severity}"]})
    return out


def _ejected_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    from epigram.agentkit.manager import AgentKitError, read_lock, sha256
    from epigram.agentkit_blocks import parse_blocks

    try:
        lock = read_lock(index.root)
    except AgentKitError:  # `epigram agent status` reports it; a damaged lock must not stop the checks
        return []
    if lock is None:
        return []
    bypasses = ["epigram agent update (your version is kept; the managed one is written to .epigram-new)"]
    out: dict[str, int] = {}
    for key, entry in lock["files"].items():
        rel, _, block_id = key.partition("#")
        path = index.root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        line = 1
        if block_id:
            try:
                block = parse_blocks(text).get(block_id)
            except ValueError:
                block = None
            if block is None:
                continue
            edited = sha256(block.body) != entry.get("sha256")
            line = text.count("\n", 0, block.start) + 1
        else:
            edited = sha256(text) != entry.get("sha256")
        if edited or (index.root / f"{rel}.epigram-new").exists():
            out.setdefault(f"{rel}:{line}", line)
    return [{"kind": "ejected_file", "where": w, "bypasses": list(bypasses)} for w in out]


def shared_cache_uses(index: ProjectIndex) -> list[tuple[str, int]]:
    """(file, line) of every ``@cache(...)`` decorator imported from epigram with ``per_tenant=False`` under ``app/``."""
    from epigram.check.index import dotted, import_aliases, walk

    out = []
    for f, tree in index.parsed(index.under("app")):
        aliases = import_aliases(tree, f.module)
        for node in walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for deco in node.decorator_list:
                if not (isinstance(deco, ast.Call) and dotted(deco.func, aliases) == "epigram.cache"):
                    continue
                for kw in deco.keywords:
                    if kw.arg == "per_tenant" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                        out.append((f.rel, kw.value.lineno))
    return out


def text_export_line(index: ProjectIndex) -> int | None:
    """epigram.toml line of ``include_text = true`` when OTLP export is on and sends text, else None."""
    cfg = index.config
    if cfg is None or not (cfg.observe.otlp.endpoint and cfg.observe.otlp.include_text):
        return None
    return index.line_of("include_text") or 1


def _shared_cache_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    return [{"kind": "shared_cache", "where": f"{rel}:{line}",
             "bypasses": ["per-tenant cache isolation (one tenant's cached answer can be served to another)"]}
            for rel, line in shared_cache_uses(index)]


def _text_export_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    from epigram.config import hosted_classifiers

    out = []
    line = text_export_line(index)
    if line is not None:
        out.append({"kind": "text_export", "where": f"epigram.toml:{line}",
                    "bypasses": ["text stays in the process (OTLP export sends prompt and output text)"]})
    for hosted in hosted_classifiers(index.config) if index.config is not None else ():
        line = guard_key_line(index, "classifier.model", index.config.profile)  # type: ignore[union-attr]
        out.append({"kind": "text_export", "where": f"epigram.toml:{line or 1}",
                    "bypasses": [f"text stays in the process (the guard classifier sends the text it checks to models.{hosted})"]})
    return out


def _python_model_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    toml = index.toml
    models = toml.get("models") if isinstance(toml, dict) else None
    if not isinstance(models, dict):
        return []
    out = []
    for name, m in models.items():
        if not isinstance(m, dict) or m.get("provider") != "python":
            continue
        line = index.line_of(f"[models.{name}]") or index.line_of("[models]")
        entry = m.get("entry") if isinstance(m.get("entry"), str) else "?"
        out.append({
            "kind": "python_model", "where": f"epigram.toml:{line or 1}",
            "bypasses": [f"built-in model engines (models.{name} runs project code {entry} in a worker)"],
        })
    return out


def _custom_guard_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    from epigram.check.index import dotted, import_aliases, walk

    out = []
    for f, tree in index.parsed(index.under("app")):
        aliases = import_aliases(tree, f.module)
        for node in walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for deco in node.decorator_list:
                if not (isinstance(deco, ast.Call)
                        and dotted(deco.func, aliases) in ("epigram.guard.custom", "epigram.guard.guard.custom")):
                    continue
                fn = deco.args[0] if deco.args else next((k.value for k in deco.keywords if k.arg == "fn"), None)
                if fn is None:
                    continue
                on = next((k.value for k in deco.keywords if k.arg == "on"), None)
                side = on.value if isinstance(on, ast.Constant) else "input"
                name = dotted(fn, {}) or "<expression>"
                out.append({"kind": "custom_guard", "where": f"{f.rel}:{deco.lineno}",
                            "bypasses": [f"built-in guards (the {side} check {name} is project code)"]})
    return out


def guard_key_line(index: ProjectIndex, key: str, profile: str | None = None) -> int | None:
    """The epigram.toml line that sets ``[guard] key`` (``"images"``, ``"classifier.on_error"``): in the profile's own table
    when it is set there, else in ``[guard]``."""
    *tables, name = key.split(".")
    found: dict[str, int] = {}
    table = ""
    for n, raw in enumerate(index.toml_text.splitlines(), 1):
        line = raw.strip()
        if m := re.match(r"\[([^\[\]]+)\]", line):
            table = m[1].replace(" ", "").replace('"', "")
        elif m := re.match(r"([\w.-]+)\s*=", line):
            found.setdefault(f"{table}.{m[1]}", n)
    for start in ((f"profile.{profile}.guard",) if profile else ()) + ("guard",):
        for path in (".".join((start, *tables, name)), *([".".join((start, *tables))] if tables else [])):
            if path in found:  # the second form is an inline table
                return found[path]
    return None


_OBSERVE = "what would be blocked is only recorded"
_ANY_IMAGE = "an answer can load an image from any host"
_ANY_LINK = "an answer can link to any host and nothing records it"
_NO_INJECTION = "requests are not checked for injection wording"


def guard_weakenings(config: Config) -> list[tuple[str, str, str | None]]:
    """(key, what it means, diagnostic code or None) for each ``[guard]`` value weaker than its default."""
    g = config.guard
    out: list[tuple[str, str, str | None]] = []
    if g.output_pii == "allow":
        out.append(("output_pii", "model output is not scanned", "F806"))
    elif "secret" not in g.output_detectors:
        out.append(("output_detectors", "a provider key in model output is not "
                    + ("masked" if g.output_pii == "mask" else "blocked"), "F806"))
    if g.images == "allow":
        out.append(("images", _ANY_IMAGE, "F806"))
    if g.links == "allow":
        out.append(("links", _ANY_LINK, None))
    if g.hidden_text == "allow":
        out.append(("hidden_text", "hidden characters in requests reach the model", "F806"))
    if g.injection == "off":
        out.append(("injection", _NO_INJECTION, None))
    if g.untrusted == "off":
        out.append(("untrusted", "ctx.untrusted does not check the text it marks", None))
    if g.classifier is not None and g.classifier.on_error == "allow":
        out.append(("classifier.on_error", "text goes through unchecked when the safety model fails", "F807"))
    if g.mode == "observe" and config.profile != "dev":
        out.append(("mode", _OBSERVE, "F808"))
    return out


def route_weakenings(handler: Any, config: Config) -> list[tuple[str, str]]:
    """(option, what it means) for each option of a route's own guard decorators weaker than the default."""
    from epigram.decorators import GUARD_ATTR

    meta = getattr(handler, GUARD_ATTR, None) or {}
    inp, out = meta.get("input") or {}, meta.get("output") or {}
    found = []
    if inp.get("injection") == "off":
        found.append(("guard.input injection", _NO_INJECTION))
    if out.get("pii") == "allow":
        found.append(("guard.output pii", "model output is not scanned"))
    if out.get("images") == "allow":
        found.append(("guard.output images", _ANY_IMAGE))
    if out.get("links") == "allow":
        found.append(("guard.output links", _ANY_LINK))
    if config.profile != "dev":
        found += [(f"guard.{side} mode", _OBSERVE) for side, o in (("input", inp), ("output", out)) if o.get("mode") == "observe"]
    return found


def _guard_weakened_entries(index: ProjectIndex) -> list[dict[str, Any]]:
    cfg = index.config
    if cfg is None:
        return []
    out = []
    for key, what, _ in guard_weakenings(cfg):
        side = "default output guard" if key.startswith("output_") else "default guard"
        out.append({"kind": "guard_weakened", "where": f"epigram.toml:{guard_key_line(index, key, cfg.profile) or 1}",
                    "bypasses": [f"{side} ([guard] {key}: {what})"]})
    for spec in index.extra.get("routes") or []:
        try:
            rel = Path(spec.file).resolve().relative_to(index.root).as_posix()
        except (ValueError, OSError):
            rel = str(spec.file)
        line = getattr(getattr(inspect.unwrap(spec.handler), "__code__", None), "co_firstlineno", 1)
        out += [{"kind": "guard_weakened", "where": f"{rel}:{line}", "bypasses": [f"default guard (@{option}: {what})"]}
                for option, what in route_weakenings(spec.handler, cfg)]
    return out


def compute(index: ProjectIndex) -> list[dict[str, Any]]:
    """Entries without ``since``, sorted."""
    entries = [
        *_add_route_entries(index), *_custom_provider_entries(index), *_unsafe_entries(index),
        *_disabled_rule_entries(index), *_ejected_entries(index), *_shared_cache_entries(index),
        *_text_export_entries(index), *_python_model_entries(index),
        *_custom_guard_entries(index), *_guard_weakened_entries(index),
    ]
    return sorted(entries, key=lambda e: (e["kind"], e["where"], e["bypasses"]))


def read(root: Path) -> list[dict[str, Any]]:
    """Entries of an existing ``.epigram/ledger.json`` (empty when absent or unreadable)."""
    try:
        data = json.loads((Path(root) / LEDGER_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _file_of(where: str) -> str:
    return where.rsplit(":", 1)[0]


def with_since(entries: list[dict[str, Any]], previous: list[dict[str, Any]], version: str = __version__) -> list[dict[str, Any]]:
    """Add ``since``: the previous value for an entry that was already in the ledger (same kind, place and bypasses; a
    moved line still matches when the file and bypasses are the same), else ``version``."""
    exact = {(p.get("kind"), p.get("where"), tuple(p.get("bypasses", []))): p.get("since") for p in previous}
    loose: dict[tuple[Any, ...], list[str]] = {}
    for p in sorted(previous, key=lambda p: str(p.get("where"))):
        key = (p.get("kind"), _file_of(str(p.get("where"))), tuple(p.get("bypasses", [])))
        loose.setdefault(key, []).append(p.get("since"))
    out = []
    for e in entries:
        key = (e["kind"], e["where"], tuple(e["bypasses"]))
        since = exact.get(key)
        if since is None:
            candidates = loose.get((e["kind"], _file_of(e["where"]), tuple(e["bypasses"])))
            since = candidates[0] if candidates and len(candidates) == 1 else None
        out.append({**e, "since": since or version})
    return out


def write(root: Path, entries: list[dict[str, Any]]) -> None:
    """Write ``.epigram/ledger.json`` (sorted keys, trailing newline); untouched when the content is the same."""
    path = Path(root) / LEDGER_PATH
    text = json.dumps({"schema": SCHEMA, "entries": entries}, indent=2, sort_keys=True) + "\n"
    try:
        if path.exists() and path.read_text(encoding="utf-8") == text:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError:
        pass  # a read-only checkout must not fail `epigram check`


def build(index: ProjectIndex, *, persist: bool = True) -> list[dict[str, Any]]:
    """The ledger of the project: computed, ``since`` carried over, and written to ``.epigram/ledger.json``."""
    entries = with_since(compute(index), read(index.root))
    if persist:
        write(index.root, entries)
    return entries
