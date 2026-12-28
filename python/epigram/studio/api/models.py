"""`GET /models`, `GET /perf` and `POST /models/{name}/test`: the configured models, how fast they answered since the
app started, and one short call to try a model."""

from __future__ import annotations

import math
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.config import KEYLESS_PROVIDERS, ModelConfig
from epigram.errors import EpigramError, HTTPError, StartupError
from epigram.studio.api._common import Endpoint
from epigram.types import Message, Usage

if TYPE_CHECKING:
    from epigram.app import Epigram

TEST_CHARS = 2000  # of the prompt, or of each text
TEST_TOKENS = 128  # the longest answer of a test


def routes(app: Epigram) -> list[Endpoint]:
    async def api_models(request: Request) -> Response:
        reg = app.registry
        status = reg.status() if reg is not None else {}
        local = reg.local_models() if reg is not None else {}
        rows = []
        for name, cfg in app.config.models.items():
            row: dict[str, Any] = {
                "name": name,
                "provider": cfg.provider,
                "model": cfg.name,
                "fallback": list(cfg.fallback),
                "price_in_per_mtok": cfg.price_in_per_mtok,
                "price_out_per_mtok": cfg.price_out_per_mtok,
                "price_per_call": cfg.price_per_call,
                "price_per_unit": cfg.price_per_unit,
                "unit": cfg.unit,
                "canary": cfg.canary or None,
                "canary_weight": cfg.canary_weight,
                "key": _key(app, cfg),
                "test": _test_kind(cfg),
                "paid": hosted(app, name),
                "file": _file(app, cfg),
                "loaded": status.get(name, {}).get("loaded", False),
                "error": status.get(name, {}).get("error"),
                "local": None,
            }
            if name in local and reg is not None:
                try:
                    eng = reg.engine_info(name)
                except StartupError:
                    eng = None
                if eng is not None:
                    row["local"] = {"path": _shown(app, Path(eng["path"])), "n_ctx": cfg.n_ctx, "max_seqs": cfg.max_seqs,
                                    "embedding": cfg.embedding, "prefix_cache": cfg.prefix_cache, "info": eng["info"],
                                    "stats": eng["stats"], "system_info": eng["system_info"]}
            rows.append(row)
        return JSONResponse({"models": rows})

    async def api_perf(request: Request) -> Response:
        return JSONResponse(_perf(app))

    async def api_test(request: Request) -> Response:
        """One short call. It is not a request of the app: no key, no budget, no record, no guard."""
        name = request.path_params["name"]
        cfg = app.config.models.get(name)
        if cfg is None:
            raise HTTPError(404, "not_found", "no such model")
        if app.registry is None:
            raise HTTPError(503, "upstream_unavailable", "starting")
        try:
            body = await request.json()
        except ValueError:
            body = None
        texts = body.get("texts") if isinstance(body, dict) else None
        kind = _test_kind(cfg)
        if kind is None:
            raise HTTPError(422, "invalid_request", "this kind of model has its test in the Playground, on its route")
        if (not isinstance(texts, list) or len(texts) != (2 if kind == "embed" else 1)
                or not all(isinstance(t, str) and t.strip() and len(t) <= TEST_CHARS for t in texts)):
            raise HTTPError(422, "invalid_request", f"send {'two texts' if kind == 'embed' else 'one prompt'}, each with "
                            f"1 to {TEST_CHARS} characters")
        if hosted(app, name) and body.get("paid") is not True:
            raise HTTPError(409, "conflict", "this call costs money; send paid = true to confirm it")
        return JSONResponse(await _test(app, name, kind, texts))

    return [
        Endpoint("GET", "/models", api_models),
        Endpoint("GET", "/perf", api_perf),
        Endpoint("POST", "/models/{name}/test", api_test),
    ]


def hosted(app: Epigram, name: str) -> bool:
    """Whether a call of this model can reach a provider that bills it: the model itself or one it falls back to."""
    if app.registry is None:
        return True
    return any(app.config.models[n].provider not in KEYLESS_PROVIDERS for n in app.registry.get(name).names)


def _shown(app: Epigram, path: Path) -> str:
    try:
        return str(path.relative_to(app.root))
    except ValueError:
        return path.name  # outside the project: file name only


def _file(app: Epigram, cfg: ModelConfig) -> dict[str, Any] | None:
    """The model file of a local or ONNX model. `bytes` is null when the file is missing."""
    if cfg.path is None:
        return None
    path = cfg.path if cfg.path.is_absolute() else app.root / cfg.path
    try:
        size = path.stat().st_size
    except OSError:
        size = None
    return {"path": _shown(app, path), "bytes": size}


def _key(app: Epigram, cfg: ModelConfig) -> dict[str, Any] | None:
    """Where the provider key comes from: the name of its environment variable and whether that is set. Never the key."""
    if cfg.provider in KEYLESS_PROVIDERS:
        return None
    pcfg = app.config.providers.get(cfg.provider)
    env = pcfg.api_key_env if pcfg is not None else None
    return {"source": cfg.key_source, "env": env, "set": bool(env and os.environ.get(env))}


def _test_kind(cfg: ModelConfig) -> str | None:
    """How Studio can try a model: "chat" (one prompt), "embed" (two texts), or None (its inputs are typed)."""
    if cfg.provider in ("onnx", "python") or cfg.endpoint is not None:
        return None
    return "embed" if cfg.embedding else "chat"


async def _test(app: Epigram, name: str, kind: str, texts: list[str]) -> dict[str, Any]:
    from epigram import pii
    from epigram.models.base import cost_usd

    model = app.registry.get(name)  # type: ignore[union-attr]
    out: dict[str, Any] = {"kind": kind, "text": None, "finish_reason": None, "similarity": None, "dimensions": None}
    t0 = time.perf_counter()
    try:
        if kind == "embed":
            a, b = await model.embed(texts)
            usage = Usage(tokens_in=model.estimate_tokens([Message(role="user", content=t) for t in texts]), tokens_out=0,
                          estimated=True)
            out |= {"similarity": _cosine(a, b), "dimensions": len(a)}
            cost = cost_usd(app.config.models[model.served_by or name], usage)
        else:
            done = await model.complete([Message(role="user", content=texts[0])], max_tokens=TEST_TOKENS)
            usage, cost = done.usage, done.cost_usd
            out |= {"text": done.text, "finish_reason": done.finish_reason}
    except (EpigramError, NotImplementedError, ValueError) as exc:
        # The message of a provider can quote what it was sent, a key included.
        status, code = (exc.status, exc.code) if isinstance(exc, HTTPError) else (503, "upstream_unavailable")
        raise HTTPError(status, code, pii.redact(str(exc))[0][:500] or type(exc).__name__) from None
    return {**out, "served_by": model.served_by, "ms": round((time.perf_counter() - t0) * 1000, 1),
            "tokens_in": usage.tokens_in, "tokens_out": usage.tokens_out, "estimated": usage.estimated, "cost_usd": cost}


def _cosine(a: list[float], b: list[float]) -> float | None:
    size = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b, strict=True)) / size if size else None


def _perf(app: Epigram) -> dict[str, Any]:
    """Per-model latency and throughput: attempt latency, time to first token, queue wait and batch size from
    the metrics histograms, token and request counters, and the engine `stats()` of local and ONNX models."""
    latency = _hist_rows(app, "epigram_model_latency_seconds")
    ttft = _hist_rows(app, "epigram_ttft_seconds")
    queue = _hist_rows(app, "epigram_queue_seconds")
    batch = _hist_rows(app, "epigram_batch_size")
    tokens: dict[str, dict[str, float]] = {}
    outcomes: dict[str, dict[str, float]] = {}
    for fam, sink in (("epigram_tokens_total", tokens), ("epigram_model_requests_total", outcomes)):
        try:
            counter = app.metrics.counter(fam)
        except KeyError:
            continue
        for key, v in counter.values.items():
            row = sink.setdefault(key[0], {})
            row[key[1]] = row.get(key[1], 0) + v  # epigram_model_requests_total also splits by canary: summed
    engines = getattr(app.registry, "_models", {}) if app.registry is not None else {}
    rows = []
    for name in app.config.models:
        stats = None
        stats_fn = getattr(engines.get(name), "stats", None)
        if callable(stats_fn):
            try:
                stats = stats_fn()
            except Exception:  # noqa: BLE001  (an engine mid-shutdown: show the metrics only)
                stats = None
        lat = latency.get(name)
        rows.append({
            "model": name, "provider": app.config.models[name].provider,
            "latency": lat, "ttft": ttft.get(name), "queue": queue.get(name),
            "batch": batch.get(name),
            "tokens_in": tokens.get(name, {}).get("in", 0), "tokens_out": tokens.get(name, {}).get("out", 0),
            "outcomes": outcomes.get(name, {}), "stats": stats,
        })
    return {"models": rows}


def _hist_rows(app: Epigram, name: str) -> dict[str, dict[str, Any]]:
    try:
        hist = app.metrics.histogram(name)
    except KeyError:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, h in hist.values.items():
        count = sum(h.counts)
        out[key[0]] = {"count": count, "mean": h.sum / count if count else None, "mean_ms": 1000 * h.sum / count if count else None,
                       "p50_ms": _ms(_quantile(hist.buckets, h.counts, 0.5)),
                       "p95_ms": _ms(_quantile(hist.buckets, h.counts, 0.95))}
    return out


# Latency percentiles are estimated from histogram buckets (upper bound of the bucket holding the rank).
def _quantile(buckets: tuple[float, ...], counts: list[int], q: float) -> float | None:
    total = sum(counts)
    if not total:
        return None
    rank, seen = q * total, 0
    for bound, n in zip((*buckets, float("inf")), counts, strict=True):
        seen += n
        if seen >= rank:
            return None if bound == float("inf") else bound
    return None


def _ms(seconds: float | None) -> float | None:
    return None if seconds is None else seconds * 1000
