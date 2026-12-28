"""`epigram doctor`: config summary (secrets masked), routes, services, model, optional component, storage and OTLP
checks. Tenant keys: the master key must load (F108; F113 when `epigram[byok]` is missing); ONNX models: the runtime
must import or `onnx_library` must exist (F113); OTLP: the endpoint must answer an empty export (a warning only:
export failures never change responses). No key, header or secret value is printed."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from epigram.cli._common import emit, format_table, load, wants_json
from epigram.diagnostics import Diagnostic, visible
from epigram.errors import EpigramError
from epigram.storage import data_dir, db_path

if TYPE_CHECKING:
    from epigram.config import Config

GGUF_MAGIC = b"GGUF"
OTLP_TIMEOUT_S = 3.0


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("doctor", parents=[common], help="check config, routes, models and storage")
    p.set_defaults(func=run)


class Report:
    """Collects check results; prints them as they happen unless `quiet` (--json)."""

    def __init__(self, quiet: bool = False) -> None:
        self.failures = 0
        self.quiet = quiet
        self.checks: list[dict[str, str]] = []
        self.diagnostics: list[Diagnostic] = []
        self.data: dict[str, Any] = {}

    def say(self, text: str = "") -> None:
        if not self.quiet:
            print(visible(text, keep="\n\t"))

    def _add(self, status: str, label: str, msg: str) -> None:
        self.checks.append({"status": status, "message": msg})
        self.say(f"  {label:<4}  {msg}")

    def ok(self, msg: str) -> None:
        self._add("ok", "ok", msg)

    def warn(self, msg: str) -> None:
        self._add("warn", "warn", msg)

    def fail(self, msg: str, diagnostic: Diagnostic | None = None) -> None:
        self.failures += 1
        self._add("fail", "FAIL", msg)
        if diagnostic is not None:
            self.diagnostics.append(diagnostic)


def _summary(config: Config, rep: Report) -> None:
    rep.say(f"Configuration (profile {config.profile})")
    rep.say(f"  server   {config.server.host}:{config.server.port}  drain {config.server.drain_seconds}s")
    rep.say(f"  storage  {data_dir(config)}  retention {config.storage.log_retention_days}d  "
            f"log_prompts {config.storage.log_prompts}")
    providers = []
    for name, p in sorted(config.providers.items()):
        key = "no api_key_env"
        key_set = bool(p.api_key_env and os.environ.get(p.api_key_env))
        if p.api_key_env:
            key = f"{p.api_key_env} is " + ("set" if key_set else "NOT set")  # never the value
        rep.say(f"  provider {name}  {p.base_url or 'default url'}  {key}")
        providers.append({"name": name, "base_url": p.base_url, "api_key_env": p.api_key_env, "key_set": key_set})
    for name, m in sorted(config.models.items()):
        extra = f"  fallback {m.fallback}" if m.fallback else ""
        rep.say(f"  model    {name}  provider {m.provider}{extra}")
    rep.data.update(
        profile=config.profile,
        storage=str(data_dir(config)),
        providers=providers,
        models=[{"name": n, "provider": m.provider, "fallback": m.fallback} for n, m in sorted(config.models.items())],
    )


def _routes_and_services(config: Config, rep: Report):
    """Print routes and services; returns the built app, or None when it does not build."""
    from epigram.app import Epigram

    rep.say("\nRoutes")
    try:
        app = Epigram(config.root, config=config)
        app.asgi()
    except EpigramError as exc:
        rep.fail(f"app does not build: {exc}", getattr(exc, "diagnostic", None))
        return
    rows = [(s.method.upper(), s.path, s.kind, s.options.get("model", "-"), _rel(s.file, config)) for s in app.routes]
    rep.say(format_table(["METHOD", "PATH", "KIND", "MODEL", "FILE"], rows) if rows else "  (no routes)")
    rep.say("\nServices")
    for svc in app.services:
        rep.say(f"  {svc.__module__}.{svc.__name__}")
    if not app.services:
        rep.say("  (none)")
    rep.data["routes"] = [dict(zip(("method", "path", "kind", "model", "file"), r, strict=True)) for r in rows]
    rep.data["services"] = [f"{svc.__module__}.{svc.__name__}" for svc in app.services]
    rep.ok(f"{len(app.routes)} route(s), {len(app.services)} service(s) discovered")
    return app


def _rel(path, config: Config) -> str:
    try:
        return str(path.relative_to(config.root))
    except ValueError:
        return str(path)


def _guard_side(side, config: Config) -> dict[str, Any]:
    """One side of a route's resolved guards. Blocklist phrases are never printed, only the source and count."""
    bl = side.blocklist
    return {
        "pii": side.pii,
        "detectors": list(side.detectors) if side.pii != "allow" else [],
        "blocklist": None if bl is None else {
            "source": bl.source if bl.source == "<list>" else _rel(Path(bl.source), config), "phrases": len(bl),
        },
        "custom": [getattr(fn, "__qualname__", "?") for fn in side.custom],
        "mode": side.mode,
        "moderation": dict(side.moderation),
    }


def guard_text(side: dict[str, Any]) -> str:
    parts = [f"mode {side['mode']}"]
    parts.append(f"pii {side['pii']}" + (f" ({','.join(side['detectors'])})" if side["detectors"] else ""))
    if "hidden_text" in side:
        parts.append(f"hidden_text {'strip' if side['hidden_text'] else 'allow'}")
    parts += [f"{k} {side[k]}" for k in ("injection", "images", "links", "leak") if k in side]
    if side.get("link_hosts"):
        parts.append(f"link_hosts {','.join(side['link_hosts'])}")
    if side["moderation"]:
        parts.append("moderation " + ",".join(f"{c}={a}" for c, a in side["moderation"].items()))
    if side.get("max_chars") is not None:
        parts.append(f"max_chars {side['max_chars']}")
    if side["blocklist"] is not None:
        parts.append(f"blocklist {side['blocklist']['source']} ({side['blocklist']['phrases']})")
    if side.get("schema"):
        parts.append(f"schema {side['schema']} (on_fail {side['on_fail']})")
    if side["custom"]:
        parts.append(f"custom {','.join(side['custom'])}")
    return "; ".join(parts)


def guard_entry(spec, config: Config) -> dict[str, Any] | None:
    """What one route runs: its decorators merged with the `[guard]` defaults. None for a route that takes no guards.
    Also used by Studio."""
    from epigram.conventions.guards import route_guards

    resolved = route_guards(spec, config, config.root)
    if resolved is None:
        return None
    inp, out = resolved.input, resolved.output
    fail = out.on_fail
    on_fail = fail.action + (f":{fail.retries or fail.model}" if fail.action != "block" else "")
    return {
        "method": spec.method.upper(), "path": spec.path, "decorated": resolved.decorated,
        "unsafe_no_guard": resolved.unsafe_no_guard,
        "input": {**_guard_side(inp, config), "max_chars": inp.max_chars, "hidden_text": inp.hidden_text,
                  "injection": inp.injection},
        "output": {**_guard_side(out, config), "schema": out.schema.__name__ if out.schema else None,
                   "on_fail": on_fail, "images": out.images, "links": out.links,
                   "link_hosts": list(out.link_hosts), "leak": out.leak},
    }


def _check_guards(app, config: Config, rep: Report) -> None:
    from epigram.config import hosted_classifiers
    from epigram.ledger import guard_weakenings, route_weakenings

    g = config.guard
    rows, routes = [], []
    for spec in app.routes:
        entry = guard_entry(spec, config)
        if entry is None:
            continue
        routes.append(entry)
        rows.append((entry["method"], spec.path, guard_text(entry["input"]), guard_text(entry["output"])))
    if not routes:
        return
    rep.say("\nGuards")
    rep.say(format_table(["METHOD", "PATH", "INPUT", "OUTPUT"], rows))
    rep.say(f"  untrusted {g.untrusted} (what ctx.untrusted does with flagged text, on every route)")
    defaults = {"input_pii": g.input_pii, "output_pii": g.output_pii, "output_detectors": list(g.output_detectors),
                "mode": g.mode, "hidden_text": g.hidden_text, "injection": g.injection, "untrusted": g.untrusted,
                "moderation": g.moderation, "images": g.images, "links": g.links, "link_hosts": list(g.link_hosts),
                "log_flagged_text": g.log_flagged_text}
    rep.data["guards"] = {"defaults": defaults, "routes": routes, "classifier": None}
    cc, hosted = g.classifier, hosted_classifiers(config)
    warnings = [f"[guard] {key} is weaker than the default{f' ({code})' if code else ''}: {what}"
                for key, what, code in guard_weakenings(config)]
    if cc is not None:
        rep.data["guards"]["classifier"] = {"model": cc.model, "format": cc.format, "on_error": cc.on_error,
                                            "hosted": bool(hosted)}
        rep.say(f"  classifier {cc.model}  format {cc.format}  on_error {cc.on_error}")
    if hosted:
        warnings.append(f"the guard classifier uses the hosted model {', '.join(hosted)}, so the text it checks leaves the process (F805)")
    for spec in app.routes:
        route = f"route {spec.method.upper()} {spec.path}"
        if spec.options.get("unsafe_no_guard"):
            warnings.append(f"{route}: unsafe_no_guard=True turns the default guards off (F801)")
        warnings += [f"{route}: @{option} is weaker than the default: {what}" for option, what in route_weakenings(spec.handler, config)]
    for w in warnings:
        rep.warn(w)
    if not warnings:
        rep.ok(f"{len(routes)} route(s) guarded")


def _magic(path) -> bytes:
    with open(path, "rb") as f:  # only the header: model files are gigabytes
        return f.read(4)


def _check_models(config: Config, rep: Report) -> None:
    rep.say("\nModels")
    if not config.models:
        rep.warn("no models configured (AI routes need one)")
    local_ok: set[str] = set()
    for name, m in sorted(config.models.items()):
        if m.provider == "local":
            assert m.path is not None
            path = m.path if m.path.is_absolute() else config.root / m.path
            if not path.is_file():
                rep.fail(f"model {name}: file not found: {m.path} (place a GGUF file there; epigram never downloads models)")
            elif _magic(path) != GGUF_MAGIC:
                rep.fail(f"model {name}: {m.path} is not a GGUF file")
            else:
                local_ok.add(name)
                rep.ok(f"model {name}: {m.path} ({path.stat().st_size} bytes)")
        elif m.provider == "mock":
            rep.ok(f"model {name}: mock")
        else:
            env = config.providers.get(m.provider).api_key_env if m.provider in config.providers else None
            env = env or {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}.get(m.provider)
            if m.provider in ("openai", "anthropic") and m.provider not in config.providers:
                rep.fail(f"model {name}: set api_key_env under [providers.{m.provider}]")
            elif env and not os.environ.get(env):
                msg = f"model {name}: environment variable {env} is not set"
                rep.fail(msg, Diagnostic.of("F106", msg, file="epigram.toml", hint=f"export {env} in your environment"))
            else:
                rep.ok(f"model {name}: {m.provider}, key variable {env or '(none required)'} is set")

    import asyncio

    import httpx

    from epigram.models.registry import ModelRegistry

    async def load_local() -> None:
        async with httpx.AsyncClient() as http:
            registry = ModelRegistry(config, http)
            try:
                await registry.startup()
                engines = {name: registry.engine_info(name) for name in sorted(local_ok)}
            finally:
                await registry.aclose()
        system_info = ""
        for name, eng in engines.items():
            system_info = eng["system_info"]
            if eng["loaded"]:
                i = eng["info"] or {}
                rep.ok(f"model {name}: loaded {i.get('name', '?')} (n_ctx_train {i.get('n_ctx_train')}, "
                       f"n_vocab {i.get('n_vocab')}, n_embd {i.get('n_embd')}, embedding {i.get('embedding')})")
            else:
                rep.fail(f"model {name}: failed to load: {eng['load_error']}")
        if system_info:
            rep.say(f"  llama.cpp  {system_info.strip()}")

    if local_ok:
        try:
            asyncio.run(load_local())
        except EpigramError as exc:
            rep.fail(f"local models: {exc}")


def _check_storage(config: Config, rep: Report) -> None:
    rep.say("\nStorage")
    directory = data_dir(config)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".doctor-probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        rep.ok(f"{directory} is writable")
    except OSError as exc:
        rep.fail(f"{directory} is not writable: {exc}")
        return
    import sqlite3

    try:
        conn = sqlite3.connect(db_path(config))
        conn.execute("SELECT 1")
        conn.close()
        rep.ok(f"{db_path(config).name} opens")
    except sqlite3.Error as exc:
        rep.fail(f"metadata database: {exc}")


def _check_components(config: Config, rep: Report) -> None:
    """F108 and F113: tenant keys need a loadable master key and `epigram[byok]`; ONNX models need the runtime."""
    tenant = sorted(n for n, m in config.models.items() if m.key_source != "env")
    onnx = sorted(n for n, m in config.models.items() if m.provider == "onnx")
    if not tenant and not onnx:
        return
    rep.say("\nOptional components")
    if tenant:
        from epigram.byok import ByokError, MasterKeyring

        try:
            ring = MasterKeyring.from_env(config.byok, os.environ)
        except ByokError as exc:
            msg = f"tenant keys ({', '.join(tenant)}): {exc}"
            rep.fail(msg, Diagnostic.of(exc.diagnostic.code, msg, hint=exc.diagnostic.hint))
        else:
            rep.ok(f"tenant keys ({', '.join(tenant)}): master key loads from {config.byok.master_key_env} "
                   f"({len(ring.ids)} key(s) in the keyring)")
            ring.wipe()
    for name in onnx:
        m = config.models[name]
        if m.onnx_library:
            lib = os.path.expanduser(m.onnx_library)
            lib_path = lib if os.path.isabs(lib) else os.path.join(config.root, lib)
            if os.path.isfile(lib_path):
                rep.ok(f"model {name}: ONNX Runtime library {m.onnx_library} exists")
            else:
                msg = f"model {name}: onnx_library {m.onnx_library} does not exist"
                rep.fail(msg, Diagnostic.of("F113", msg, file="epigram.toml", hint="fix the path or remove onnx_library"))
            continue
        try:
            import onnxruntime  # noqa: F401  (an installed but broken runtime fails here)
        except Exception as exc:  # noqa: BLE001
            msg = f"model {name}: ONNX Runtime does not import: {type(exc).__name__}"
            rep.fail(msg, Diagnostic.of("F113", msg, hint='reinstall it with `pip install "epigram[onnx]"`'))
        else:
            rep.ok(f"model {name}: ONNX Runtime imports")


def _check_packages(config: Config, rep: Report) -> None:
    """requirements.txt: whether an image could use it, and whether its packages are installed here too."""
    from importlib import metadata

    from epigram.conventions.requirements import export_hint, read

    reqs = read(Path(config.root))
    hint = export_hint(Path(config.root))
    rep.data["requirements"] = reqs.manifest() if reqs is not None else None
    if reqs is None and hint is None:
        return
    rep.say("\nPackages")
    if reqs is None:
        rep.warn(str(hint))
        return
    for problem in reqs.problems:
        rep.warn(f"{problem} (`epigram build` and `epigram deploy` stop here)")
    absent = []
    for name in sorted(reqs.packages):
        try:
            metadata.distribution(name)
        except metadata.PackageNotFoundError:
            absent.append(name)
    if absent:
        rep.warn(f"requirements.txt: not installed here: {', '.join(absent)} (`pip install -r requirements.txt`)")
    if not reqs.problems:
        rep.ok(f"requirements.txt: {len(reqs.packages)} package(s) go into the image")


def _check_otlp(config: Config, rep: Report) -> None:
    """OTLP reachability: POST an empty export to `<endpoint>/v1/traces` (no span, no text)."""
    otlp = config.observe.otlp
    if not otlp.endpoint:
        return
    import httpx

    from epigram.observe.otlp import parse_headers, traces_url

    rep.say("\nOTLP export")
    url = traces_url(otlp.endpoint)
    headers = parse_headers(os.environ.get(otlp.headers_env, "")) if otlp.headers_env else {}
    if otlp.headers_env and not headers:
        rep.warn(f"headers_env {otlp.headers_env} is unset or empty; exporting without extra headers")
    try:
        r = httpx.post(url, json={"resourceSpans": []}, headers=headers, timeout=OTLP_TIMEOUT_S)
    except httpx.HTTPError as exc:
        rep.warn(f"OTLP endpoint {url} is not reachable ({type(exc).__name__}); traces will be dropped and counted")
        return
    if 200 <= r.status_code < 300:
        rep.ok(f"OTLP endpoint {url} accepts exports (HTTP {r.status_code})")
    else:
        rep.warn(f"OTLP endpoint {url} answered HTTP {r.status_code} to an empty export; check the URL and headers")
    rep.data["otlp"] = {"url": url, "status": r.status_code}


def run(args: argparse.Namespace) -> int:
    config = load(args)  # ConfigError -> exit 2 in main
    rep = Report(quiet=wants_json(args))
    _summary(config, rep)
    app = _routes_and_services(config, rep)
    if app is not None:
        _check_guards(app, config, rep)
    _check_models(config, rep)
    _check_components(config, rep)
    _check_packages(config, rep)
    _check_storage(config, rep)
    _check_otlp(config, rep)
    rep.say()
    rep.say(f"doctor: {rep.failures} problem(s) found" if rep.failures else "doctor: all checks passed")
    data = {**rep.data, "checks": rep.checks, "failures": rep.failures}
    # Human output stays the check list above; diagnostics are part of the JSON envelope only.
    return emit(args, command="doctor", ok=not rep.failures, data=data,
                diagnostics=rep.diagnostics if wants_json(args) else ())
