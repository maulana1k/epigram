"""ModelRegistry and ResolvedModel, with `predict` and dispatch to the `onnx`,
`python` and `protocol = "http"` engines; each engine module is imported only when a model uses it."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from epigram.byok import ByokError, Secret, resolve_key
from epigram.config import Config, ModelConfig, ProviderConfig
from epigram.errors import StartupError, UpstreamError
from epigram.models._http import _TENANT_KEY, using_key
from epigram.models.base import Model, build_messages, check_opts
from epigram.models.toolcalls import ToolSpec

if TYPE_CHECKING:
    import httpx

    from epigram.byok import SecretStore
from epigram.types import Completion, Delta, Message, Prediction, Usage

log = logging.getLogger("epigram.models")

OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"


def _build_local(name: str, cfg: ModelConfig, config: Config) -> Model:
    """LocalModel with `path` resolved against the project root. Loading happens in `ModelRegistry.startup()`."""
    from epigram.models.local import LocalModel

    if cfg.path is None:
        raise StartupError(f"models.{name}: provider \"local\" needs path (a GGUF file)")
    path = cfg.path if cfg.path.is_absolute() else Path(config.root) / cfg.path
    return LocalModel(name, cfg.model_copy(update={"path": path}))


def _build_onnx(name: str, cfg: ModelConfig, config: Config) -> Model:
    """OnnxModel with `path` resolved against the project root. Loading happens in `ModelRegistry.startup()`."""
    from epigram.models.onnx import OnnxModel

    if cfg.path is None:
        raise StartupError(f"models.{name}: provider \"onnx\" needs path (an .onnx file)")
    path = cfg.path if cfg.path.is_absolute() else Path(config.root) / cfg.path
    return OnnxModel(name, cfg.model_copy(update={"path": path}))


PYRUNNER_MODULE = "epigram.models.pyrunner"


def _build_python(name: str, cfg: ModelConfig, config: Config) -> Model:
    """The Python model runner: `epigram.models.pyrunner.PythonModel(name, cfg, project_root)`, imported lazily.
    Its workers start in `ModelRegistry.startup()`."""
    try:
        pyrunner = importlib.import_module(PYRUNNER_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name != PYRUNNER_MODULE:
            raise
        raise StartupError(
            f"models.{name}: provider \"python\" needs the Python model runner ({PYRUNNER_MODULE}), "
            "which this epigram build does not include"
        ) from None
    return pyrunner.PythonModel(name, cfg, Path(config.root))


def _provider_cfg(config: Config, provider: str) -> ProviderConfig:
    pcfg = config.providers.get(provider)
    if pcfg is None:
        pcfg = ProviderConfig()
    if provider == "openai" and pcfg.base_url is None:
        pcfg = pcfg.model_copy(update={"base_url": OPENAI_DEFAULT_BASE_URL})
    return pcfg


def canary_bucket(ident: str, model: str, seed: str) -> float:
    """A stable number in [0, 1) for (tenant or key id, model name, canary seed): the request goes to the canary when
    it is below `canary_weight`."""
    digest = hashlib.blake2b(f"{ident}\0{model}\0{seed}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 18446744073709551616.0  # 2**64


class ModelObserver(Protocol):
    def begin(self, i: int) -> Any: ...

    def end(self, token: Any, first: float | None, outcome: str) -> None: ...


class ModelCall:
    """One call of a `ResolvedModel`, as its account sees it: what was reserved, then what the model did."""

    __slots__ = ("cut", "est_in", "estimate", "held", "key_source", "model", "name", "parts", "seen", "span", "usage")

    def __init__(self, model: ResolvedModel, est_in: int, estimate: int, held: float):
        self.model = model
        self.est_in, self.estimate, self.held = est_in, estimate, held  # input tokens, tokens debited, USD reserved
        self.name = model.names[0]  # the model of the chain that worked on it last
        self.key_source: Literal["env", "tenant"] = "env"
        self.span: Any = None  # the observer's token of the last attempt
        self.parts: list[str] = []  # the text the model produced
        self.usage: Usage | None = None  # as reported
        self.cut = False  # stopped by us while the model worked on it: the provider may bill it all the same
        self.seen: Any = None  # the dev recorder's entry of the last attempt


class CallAccount(Protocol):
    async def begin(self, model: ResolvedModel, messages: list[Message] | None, opts: dict[str, Any]) -> ModelCall:
        """Before a call: reserve what it may cost, or raise. `messages` is None for `predict`."""
        ...

    async def end(self, call: ModelCall) -> None:
        """After a call, however it ended: charge it. Never raises."""
        ...

    def opened(self, stream: Any) -> None: ...

    def closed(self, stream: Any) -> None: ...


class ResolvedModel:
    """Primary model plus its fallback chain."""

    def __init__(
        self,
        names: list[str],
        models: list[Model],
        *,
        configs: list[ModelConfig] | None = None,
        providers: list[ProviderConfig] | None = None,
        secrets: SecretStore | None = None,
    ):
        self.names = names
        self._models = models
        self.served_by: str | None = None
        # Set by the pipeline: reserves the budget before each call and charges the call after it.
        self.account: CallAccount | None = None
        # Set by the pipeline to the tenant id: local models scope their prefix cache by it unless the caller
        # passes prefix_scope explicitly (hosted models ignore the option).
        self.prefix_scope: str | None = None
        # BYOK: the tenant whose stored provider key models with key_source "tenant" or
        # "tenant_or_env" use. Set by the pipeline per request; None means no tenant (no tenant key).
        self.key_tenant: str | None = None
        # Where the key of the latest model attempt came from ("env" or "tenant"); after a successful call, the key of
        # the model that served it. Goes to usage rows and event records.
        self.key_source_used: Literal["env", "tenant"] = "env"
        self._configs = configs
        self._providers = providers
        self._secrets = secrets
        # Set by the pipeline per request: `begin(i) -> token` and `end(token, first_text_time, outcome)` around every
        # model attempt (the `epigram.model` span and per-model metrics). Hooks here (and in `account`) instead of a
        # wrapper per model keep the streaming path at one async generator per token.
        self.observer: ModelObserver | None = None
        # Set by the dev recorder, in the dev profile only: gives the model to call for an attempt, wrapped so that what
        # is sent and answered is recorded. A wrapper here costs other profiles one comparison per attempt.
        self.tap: Callable[[ResolvedModel, int, Model, ModelCall | None], Model] | None = None
        # Set by the pipeline on schema routes: the route's JSON Schema. Every model attempt then
        # gets its own way of asking for it (`epigram.guard.schema.call_opts`: provider structured-output mode, local
        # grammar plus a schema description, or instructions in the system message).
        self.output_schema: dict[str, Any] | None = None
        # Set by the agent loop: the tools (`epigram.models.toolcalls.ToolSpec`) every model attempt offers.
        self.tools: tuple[ToolSpec, ...] = ()
        # True when `ModelRegistry.pick` routed this request to the requested model's canary: `names`
        # is then the canary's own chain (its fallbacks apply). Records, `epigram.model` spans and
        # `epigram_model_requests_total` carry it.
        self.canary = False

    def _attempt_opts(self, i: int, opts: dict[str, Any]) -> dict[str, Any]:
        if self.tools:
            if not getattr(self._models[i], "supports_tools", False):
                raise NotImplementedError(f"model {self.names[i]!r} cannot call tools")
            opts = {**opts, "_tools": self.tools}
        if self.output_schema is None:
            return opts
        from epigram.guard.schema import call_opts

        return call_opts(self._models[i], self.output_schema, opts)

    def _with_scope(self, opts: dict[str, Any]) -> dict[str, Any]:
        if self.prefix_scope is not None and opts.get("prefix_scope") is None:
            opts["prefix_scope"] = self.prefix_scope
        return opts

    async def _key(self, i: int) -> tuple[Secret | None, Literal["env", "tenant"]]:
        """The tenant key for model `i` (None: the adapter reads its env key as before) and its source. Raises
        HTTPError 403 `provider_key_missing` before the model is called; never falls back to the app key for
        key_source "tenant"."""
        if self._configs is None or self._providers is None or self._configs[i].key_source == "env":
            return None, "env"
        if getattr(self._models[i], "keyless", False):  # a scripted test model (epigram.testing mock_model) takes no key
            return None, "env"
        try:
            secret, source = await resolve_key(self._configs[i], self._providers[i], self.key_tenant, self._secrets)
        except ByokError as exc:
            log.error("%s", exc.diagnostic.render())  # F902: never carries key material
            raise
        return (secret, "tenant") if source == "tenant" else (None, "env")

    def estimate_sent(self, messages: list[Message], opts: dict[str, Any]) -> int:
        """The input estimate of a call: `messages`, the `system` option, and what a schema route adds to them."""
        def size(sent: list[Message]) -> int:
            first: Any = self._models[0]
            if self.tools and getattr(first, "supports_tools", False):
                return first.estimate_tokens(sent, self.tools)  # each model writes the tools in its own way
            return first.estimate_tokens(sent)

        if self.output_schema is None:
            return size(build_messages(messages, opts))
        most = 0
        for i in range(len(self._models)):  # each model of the chain asks for the schema in its own way
            sent = self._attempt_opts(i, opts)
            extra = [Message(role="system", content=json.dumps(sent["_format"]))] if "_format" in sent else []
            most = max(most, size([*build_messages(messages, sent), *extra]))
        return most

    def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:
        """The deltas of the first model of the chain that starts to answer. Nothing runs before the first read."""
        me: list[Any] = []  # the generator itself, for its account
        agen = self._stream(messages, opts, me)
        me.append(agen)
        return agen

    async def _stream(self, messages: list[Message], opts: dict[str, Any], me: list[Any]) -> AsyncIterator[Delta]:
        check_opts(opts, public=True)
        opts = self._with_scope(opts)
        self.served_by = None
        last: UpstreamError | None = None
        obs, acct = self.observer, self.account
        call = await acct.begin(self, messages, opts) if acct is not None else None
        parts: list[str] = call.parts if call is not None else []
        try:
            if acct is not None:
                acct.opened(me[0])
            for i, model in enumerate(self._models):
                secret, source = await self._key(i)
                self.key_source_used = source  # the key of the latest attempt, also when it fails
                started = False
                span = obs.begin(i) if obs is not None else None
                if call is not None:
                    call.name, call.key_source, call.span = model.name, source, span
                first: float | None = None
                outcome = "error"
                asked = model if self.tap is None else self.tap(self, i, model, call)
                try:
                    async with contextlib.aclosing(asked.stream(messages, **self._attempt_opts(i, opts))) as inner:
                        if secret is None and _TENANT_KEY.get() is None:
                            # Env key (the common case): no key to scope, so iterate the adapter directly.
                            async for d in inner:
                                if not started:
                                    started = True
                                    self.served_by = model.name
                                text = d.text
                                if text:
                                    if first is None:
                                        first = time.perf_counter()
                                    parts.append(text)
                                if d.usage is not None and call is not None:
                                    call.usage = d.usage
                                yield d
                        else:
                            step = inner.__anext__
                            while True:
                                with using_key(secret):  # the key is visible only while the adapter runs
                                    try:
                                        d = await step()
                                    except StopAsyncIteration:
                                        break
                                if not started:
                                    started = True
                                    self.served_by = model.name
                                text = d.text
                                if text:
                                    if first is None:
                                        first = time.perf_counter()
                                    parts.append(text)
                                if d.usage is not None and call is not None:
                                    call.usage = d.usage
                                yield d
                    outcome = "ok"
                    if not started:
                        self.served_by = model.name
                    return
                except UpstreamError as exc:
                    if started or not exc.retryable:
                        raise
                    last = exc
                except (GeneratorExit, asyncio.CancelledError):
                    outcome = "cancelled"
                    self.served_by = model.name
                    if call is not None:
                        call.cut = True
                    raise
                finally:
                    if span is not None:
                        obs.end(span, first, outcome)  # type: ignore[union-attr]
            assert last is not None
            raise last
        finally:
            if acct is not None and call is not None:
                acct.closed(me[0])
                await acct.end(call)
            me.clear()

    async def _attempt(self, i: int, invoke: Callable[[], Awaitable[Any]], call: ModelCall | None) -> Any:
        """One non-streaming call of model `i` with its key in scope, observed (span and metrics) when instrumented."""
        secret, source = await self._key(i)
        self.key_source_used = source
        obs = self.observer
        span = obs.begin(i) if obs is not None else None
        if call is not None:
            call.name, call.key_source, call.span = self._models[i].name, source, span
        outcome = "error"
        try:
            with using_key(secret):
                out = await invoke()
            outcome = "ok"
            return out
        except asyncio.CancelledError:
            outcome = "cancelled"
            self.served_by = self._models[i].name
            if call is not None:
                call.cut = True
            raise
        finally:
            if span is not None:
                obs.end(span, None, outcome)  # type: ignore[union-attr]

    async def _first_ok(
        self, make: Callable[[int, Model], Callable[[], Awaitable[Any]]], messages: list[Message] | None = None,
        opts: dict[str, Any] | None = None,
    ) -> Any:
        """The result of the first model of the chain that does not fail with a retryable UpstreamError."""
        self.served_by = None
        last: UpstreamError | None = None
        acct = self.account
        call: ModelCall | None = None
        try:
            for i, model in enumerate(self._models):
                if acct is not None and call is None:
                    call = await acct.begin(self, messages, opts or {})
                asked = model if self.tap is None else self.tap(self, i, model, call)
                try:
                    out = await self._attempt(i, make(i, asked), call)
                except BaseException as exc:
                    if call is not None:
                        text, call.usage = getattr(exc, "partial", ("", None))  # see `collect`
                        if text:
                            call.parts.append(text)
                    if not isinstance(exc, UpstreamError) or not exc.retryable:
                        raise
                    last = exc
                    if acct is not None and call is not None and (call.parts or call.usage is not None):
                        ended, call = call, None  # it is billed, so the next model is a call of its own
                        await acct.end(ended)
                    continue
                self.served_by = model.name
                if call is not None:
                    if isinstance(out, Completion):
                        call.parts.append(out.text)
                        call.usage = out.usage
                    elif isinstance(out, Prediction):
                        call.usage = out.usage
                    else:  # embeddings: no provider usage reaches us
                        call.usage = Usage(tokens_in=call.est_in, tokens_out=0, estimated=True)
                return out
            assert last is not None
            raise last
        finally:
            if acct is not None and call is not None:
                await acct.end(call)

    async def complete(self, messages: list[Message], **opts: Any) -> Completion:
        check_opts(opts, public=True)
        opts = self._with_scope(opts)
        return await self._first_ok(lambda i, m: lambda: m.complete(messages, **self._attempt_opts(i, opts)), messages, opts)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        sent = [Message(role="user", content=t) for t in texts] if self.account is not None else None
        return await self._first_ok(lambda i, m: lambda: m.embed(texts), sent, {"max_tokens": 0})

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        """`predict` on the first model of the chain that does not fail with a retryable UpstreamError.
        An LLM model raises NotImplementedError (F404)."""
        return await self._first_ok(lambda i, m: lambda: m.predict(inputs, **opts))

    def estimate_tokens(self, messages: list[Message]) -> int:
        return self._models[0].estimate_tokens(messages)


class ModelRegistry:
    def __init__(self, config: Config, http: httpx.AsyncClient | None):
        """`http` may be None when no model needs a provider over HTTP (`KEYLESS_PROVIDERS` only)."""
        self.config = config
        self.http = http
        self._models: dict[str, Model] = {}
        # BYOK store for models with key_source "tenant" / "tenant_or_env"; set at startup by the app
        # (`epigram.byok.open_secret_store`). None: those models answer provider_key_missing (403).
        self.secrets: SecretStore | None = None
        self._pcfgs = {name: _provider_cfg(config, m.provider) for name, m in config.models.items()}
        for name, mcfg in config.models.items():
            self._models[name] = self._build(name, mcfg)

    def _build(self, name: str, mcfg: ModelConfig) -> Model:
        provider = mcfg.provider
        if provider == "mock":
            from epigram.models.mock import MockModel

            return MockModel(name, mcfg)
        if provider == "local":
            return _build_local(name, mcfg, self.config)
        if provider == "onnx":
            return _build_onnx(name, mcfg, self.config)
        if provider == "python":
            return _build_python(name, mcfg, self.config)
        if self.http is None:
            raise StartupError(f"models.{name}: provider {provider!r} needs an HTTP client")
        if provider == "anthropic":
            from epigram.models.anthropic import AnthropicModel

            return AnthropicModel(name, mcfg, _provider_cfg(self.config, "anthropic"), self.http)
        if provider in self.config.providers and self.config.providers[provider].protocol == "http":
            from epigram.models.http_api import HttpApiModel

            pcfg = _provider_cfg(self.config, provider)
            if not pcfg.base_url:
                raise StartupError(f"models.{name}: provider {provider!r} needs providers.{provider}.base_url")
            return HttpApiModel(name, mcfg, pcfg, self.http)
        if provider == "openai" or provider in self.config.providers:
            from epigram.models.openai_compat import OpenAICompatModel

            pcfg = _provider_cfg(self.config, provider)
            if not pcfg.base_url:
                raise StartupError(f"models.{name}: provider {provider!r} needs providers.{provider}.base_url")
            return OpenAICompatModel(name, mcfg, pcfg, self.http)
        raise StartupError(f"models.{name}: unknown provider {provider!r}")

    def _chain(self, name: str) -> list[str]:
        order: list[str] = []

        def walk(n: str) -> None:
            if n in order:
                return
            order.append(n)
            for f in self.config.models[n].fallback:
                walk(f)

        walk(name)
        return order

    def get(self, name: str) -> ResolvedModel:
        if name not in self._models:
            raise StartupError(f"unknown model {name!r}; defined models: {', '.join(sorted(self._models)) or 'none'}")
        names = self._chain(name)
        configs = [self.config.models[n] for n in names]
        return ResolvedModel(
            names,
            [self._models[n] for n in names],
            configs=configs,
            providers=[self._pcfgs[n] for n in names],
            secrets=self.secrets,
        )

    def pick(self, name: str, tenant_id: str | None, key_id: str | None) -> ResolvedModel:
        """`get(name)`, or `get(canary)` marked `canary = True` for `canary_weight` of tenants.

        Sticky: the pick hashes the tenant id (the key id without a tenant), the model name and `canary_seed`, so one
        tenant always sees one version while the config is unchanged. A request with neither (an `unsafe_public`
        route) always gets the model itself. No storage is read or written (A23)."""
        cfg = self.config.models.get(name)
        if cfg is None or not cfg.canary or cfg.canary_weight <= 0.0:
            return self.get(name)
        ident = tenant_id if tenant_id is not None else key_id
        if ident is None or not canary_bucket(ident, name, cfg.canary_seed) < cfg.canary_weight:
            return self.get(name)
        resolved = self.get(cfg.canary)
        resolved.canary = True
        return resolved

    def override(self, name: str, model: Model) -> None:
        """Replace the model registered as `name` (tests and `epigram.testing`). The name must be configured."""
        if name not in self._models:
            raise StartupError(f"unknown model {name!r}; defined models: {', '.join(sorted(self._models)) or 'none'}")
        self._models[name] = model

    def status(self) -> dict[str, dict[str, Any]]:
        """Per-model readiness for /readyz: `{"loaded": bool, "error": str | None}`.

        Hosted and mock models are loaded as soon as they are configured. Local models report `loaded` and
        `load_error` from `LocalModel` (set by `startup()`).
        """
        out: dict[str, dict[str, Any]] = {}
        for name, model in self._models.items():
            loaded = getattr(model, "loaded", True)
            out[name] = {"loaded": bool(loaded), "error": getattr(model, "load_error", None)}
        return out

    def local_models(self) -> dict[str, Any]:
        from epigram.models.local import LocalModel

        return {n: m for n, m in self._models.items() if isinstance(m, LocalModel)}

    def engine_info(self, name: str) -> dict[str, Any]:
        """For `epigram doctor` and Studio: a local model's load state, engine `info()` and `stats()`, plus
        llama.cpp's system info. Raises StartupError for an unknown or non-local model."""
        from epigram import _core

        model = self.local_models().get(name)
        if model is None:
            raise StartupError(f"model {name!r} is not a configured local model")
        return {
            "loaded": model.loaded,
            "load_error": model.load_error,
            "path": str(model.config.path),
            "info": model.info(),
            "stats": model.stats(),
            "system_info": _core.llama_system_info(),
        }

    def engine_samples(self, key: str) -> list[tuple[dict[str, str], float]]:
        """One `({"model": name}, stats[key])` sample per loaded local model (metrics collectors)."""
        out: list[tuple[dict[str, str], float]] = []
        for name, model in sorted(self.local_models().items()):
            st = model.stats()
            if st is not None:
                out.append(({"model": name}, float(st[key])))
        return out

    def _startable(self) -> dict[str, Any]:
        """Models with an engine to load at startup: local (GGUF), onnx and python models (anything with `start`)."""
        return {n: m for n, m in self._models.items() if callable(getattr(m, "start", None))}

    async def startup(self) -> None:
        """Loads local, onnx and python models in parallel (each loads in its own thread or worker). A failed load is
        logged and reported by `status()` (`/readyz` stays not ready for routes that use it); it does not stop the
        app."""
        engines = self._startable()
        if not engines:
            return
        loop = asyncio.get_running_loop()
        results = await asyncio.gather(*(m.start(loop) for m in engines.values()), return_exceptions=True)
        for (name, model), res in zip(engines.items(), results, strict=True):
            if isinstance(res, BaseException):
                if not getattr(model, "load_error", None):
                    model.load_error = str(res)
                log.error("model %s failed to load: %s", name, model.load_error)
            else:
                info_fn = getattr(model, "info", None)
                info = (info_fn() if callable(info_fn) else None) or {}
                log.info("model %s loaded: %s", name, info.get("name", model.config.provider))

    async def aclose(self) -> None:
        for m in self._models.values():
            await m.aclose()


ENGINE_METRICS: tuple[tuple[str, str, str, str], ...] = (
    ("epigram_engine_active", "gauge", "Active sequences in the local engine, by model.", "active"),
    ("epigram_engine_queued", "gauge", "Requests queued for a sequence slot in the local engine, by model.", "queued"),
    ("epigram_engine_prefix_hits_total", "counter", "Prefix cache hits in the local engine, by model.", "prefix_hits"),
    ("epigram_engine_decode_tokens_per_second", "gauge",
     "Local engine decode throughput (moving average, tokens/s), by model.", "decode_tok_s_ewma"),
)


def register_engine_metrics(metrics: Any, registry: Callable[[], ModelRegistry | None]) -> None:
    """Register the engine collectors once per app; `registry()` returns the current registry (or None)."""

    def collector(key: str) -> Callable[[], list[tuple[dict[str, str], float]]]:
        def fn() -> list[tuple[dict[str, str], float]]:
            reg = registry()
            return reg.engine_samples(key) if reg is not None else []

        return fn

    for name, kind, help_text, key in ENGINE_METRICS:
        metrics.register_collector(name, kind, help_text, collector(key))
