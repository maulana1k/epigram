"""Exact response cache: options, keys, the stored value and the store seam.

`@cache` (in `epigram.decorators`, so route files stay light) marks a `@chat`, `@generate` or `@predict` route. The
pipeline looks the request up after auth, body parsing, the input caps and the request bucket, and before the token
bucket, the budget check and the handler. A hit replays the stored response (one SSE delta plus `done`, or the JSON
body) without calling the handler or a model: it charges the request bucket only, costs nothing, and records the
original cost as `saved_usd`. A miss runs the route; a successful, complete response (status 200, finish reason
`stop` or `length`, no cancellation) is stored after it has been sent.

Key (`request_key`): SHA-256 over a format tag, the route (method and path), the route kind, the decorator options,
the model fallback chain with the output-relevant settings of each model (provider, model id, path, entry,
endpoint, request form, default `max_tokens`), the route's prompt version (`prompt=`, its reference and the
SHA-256 of its file), the route's resolved guards (`_guard_identity`: input and output PII action
and effective detectors after the `[guard]` defaults, `max_chars`, blocklist content hashes, schema name, module file and
JSON Schema hash, `on_fail`, custom guards by name, module file and default and closure values (`_fn_identity`), `unsafe_no_guard`, the mode, link, leak, injection and
moderation settings, the classifier, the injection rules version and the epigram version, since an upgrade can change what
a scanner finds), the `@predict` output type, and the
request: normalized messages
(role and content) or prompt plus `max_tokens` (effective cap and request value) and `temperature`, or the
`@predict` input as the handler gets it (`body_identity`), and the path parameters. The `stream` flag is not part of
the key: a stored answer replays as SSE or JSON. Any change to one of these parts is a miss.

`body_identity` reads the Python value, not its JSON: `model_dump` masks a `SecretStr` and leaves out an excluded field,
so two different requests would share an answer. A type it cannot read in full makes the request uncacheable
(`NotKeyable`). A key over a value that the JSON hides is an HMAC with a random key of this process (`_PROCESS_KEY`):
a plain hash of a short secret could be found by trying them all, with the database and the source code in hand. Such
entries are not found again after a restart.

Guards and the cache: the key is built from the request after the input guards (a masked request is looked up
masked), and the stored value is the answer after the output guards (what the client was sent), so a replay never
holds text the output guards did not pass. A request that a guard flagged in observe mode, or that a check could not
look at, is not stored at all. A replay does not run the output guards again; changing a route's guard
settings (or the `[guard]` defaults it uses) changes the key, so an answer stored under the old settings is never
served under the new ones.

Scope: the tenant id (default `per_tenant=True`), so a lookup never sees another tenant's entries; `public` for
`unsafe_public` routes (no tenant: every anonymous caller shares the route's entries); `shared` with
`per_tenant=False` (F804 and a `shared_cache` ledger entry).

What is stored (and what is not): the key is a hash, so prompt and input text are **never** stored in the cache.
The value holds what a replay needs: the response text (or the `@predict` output JSON), the finish reason, the
served model name, the original usage and cost. The response text is stored verbatim whatever `[storage]
log_prompts` says (a redacted answer could not be replayed); `log_prompts` governs the event log, which records a
hit like any request (redacted by default). Entries live in `metadata.db` (table `cache_entries`), expire at their
TTL, are evicted least-recently-used above `[cache] max_bytes`, and `epigram purge --tenant` deletes the tenant's
scope (`shared` and `public` entries carry no tenant id and are not purged per tenant).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sys
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from enum import Enum
from functools import partial
from ipaddress import (
    IPv4Address,
    IPv4Interface,
    IPv4Network,
    IPv6Address,
    IPv6Interface,
    IPv6Network,
)
from pathlib import Path, PurePath
from types import CodeType, FunctionType, MappingProxyType, MethodType
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from uuid import UUID
from weakref import WeakKeyDictionary

import pydantic
import pydantic_core
from pydantic import AnyUrl, BaseModel, SecretBytes, SecretStr

from epigram.types import File, Tensor

if TYPE_CHECKING:
    from epigram.config import Config
    from epigram.conventions.guards import RouteGuards
    from epigram.conventions.prompts import PromptRegistry

CACHEABLE_KINDS = frozenset({"chat", "generate", "predict"})
SHARED_SCOPE = "shared"
PUBLIC_SCOPE = "public"
KEY_FORMAT = "epigram.cache/2"
_DURATION = re.compile(r"^([1-9]\d*)([smhd])$")
_UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# Output-relevant model settings in the key (prices, key source and tuning knobs are left out on purpose).
_MODEL_FIELDS = ("provider", "name", "path", "entry", "endpoint", "request", "max_tokens")


class CacheOptionError(ValueError):
    """Bad `@cache` use (F405): a route kind that cannot be cached, or an invalid option value."""


@dataclass(frozen=True, slots=True)
class CacheOptions:
    exact: bool
    ttl_s: float
    per_tenant: bool


def parse_duration(text: str) -> float:
    """"30s", "10m", "1h", "7d" to seconds."""
    m = _DURATION.match(text) if isinstance(text, str) else None
    if m is None:
        raise CacheOptionError(f"ttl must be a duration such as '30s', '10m', '1h' or '7d'; got {text!r}")
    return float(int(m.group(1)) * _UNIT_S[m.group(2)])


def cache_options(raw: dict[str, Any] | None, kind: str, config: Config | None = None) -> CacheOptions | None:
    """Validated options of a route's `@cache`, or None without one. Raises `CacheOptionError` (F405)."""
    if raw is None:
        return None
    if kind not in CACHEABLE_KINDS:
        what = "plain routes" if kind == "plain" else f"@{kind} routes"
        raise CacheOptionError(f"@cache cannot be used on {what}; it caches @chat, @generate and @predict routes")
    exact, ttl, per_tenant = raw.get("exact", True), raw.get("ttl"), raw.get("per_tenant", True)
    if not isinstance(exact, bool):
        raise CacheOptionError(f"@cache exact must be True or False; got {exact!r}")
    if not exact:
        raise CacheOptionError("@cache(exact=False) enables no cache (semantic caching is not available yet)")
    if not isinstance(per_tenant, bool):
        raise CacheOptionError(f"@cache per_tenant must be True or False; got {per_tenant!r}")
    if ttl is None:
        ttl = config.cache.default_ttl if config is not None else "1h"
    return CacheOptions(exact=True, ttl_s=parse_duration(ttl), per_tenant=per_tenant)


# ------------------------------------------------------------------ stored value


@dataclass(frozen=True, slots=True)
class CachedResponse:
    """What a replay needs. `cost_usd` is the original cost (saved per hit); `tokens_*` and `units` the original
    usage. `text` and `finish_reason` for `@chat`/`@generate`, `output` (JSON) for `@predict`, with the paths in it of
    files and bytes, which a record must leave out (`binary`)."""

    model: str
    cost_usd: float
    tokens_in: int = 0
    tokens_out: int = 0
    units: float = 0.0
    text: str = ""
    finish_reason: str = "stop"
    output: Any = None
    binary: Sequence[Sequence[str | int]] = ()

    def to_bytes(self) -> bytes:
        d: dict[str, Any] = {"model": self.model, "cost_usd": self.cost_usd, "tokens_in": self.tokens_in,
                             "tokens_out": self.tokens_out, "units": self.units, "finish_reason": self.finish_reason}
        if self.output is not None:
            d["output"] = self.output
            if self.binary:
                d["binary"] = self.binary
        else:
            d["text"] = self.text
        return json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_bytes(cls, raw: bytes) -> CachedResponse:
        d = json.loads(raw)
        return cls(model=str(d["model"]), cost_usd=float(d["cost_usd"]), tokens_in=int(d.get("tokens_in", 0)),
                   tokens_out=int(d.get("tokens_out", 0)), units=float(d.get("units", 0.0)),
                   text=str(d.get("text", "")), finish_reason=str(d.get("finish_reason", "stop")),
                   output=d.get("output"), binary=d.get("binary", ()))


@runtime_checkable
class CacheStore(Protocol):
    """Storage seam (C2, C3). `scope` is the tenant id, `public` or `shared`; `key` a 32-byte SHA-256."""

    async def get(self, scope: str, key: bytes) -> CachedResponse | None: ...

    async def put(self, scope: str, key: bytes, value: CachedResponse, ttl_s: float) -> None: ...

    async def purge_tenant(self, tenant_id: str) -> int: ...


# ------------------------------------------------------------------ keys


def _dumps(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def route_digest(
    method: str,
    path: str,
    kind: str,
    options: dict[str, Any],
    chain: list[str],
    config: Config,
    prompts: PromptRegistry | None = None,
    guards: RouteGuards | None = None,
) -> bytes:
    """The per-route part of the key (computed once per route): route, kind, decorator options, model chain, the
    route's prompt version (reference and file hash, so a prompt file changed in the dev profile is a miss) and the
    route's resolved guards (`_guard_identity`)."""
    opts: dict[str, Any] = {}
    for k, v in options.items():
        if k in ("input", "output") and isinstance(v, type):
            v = f"{v.__module__}.{v.__qualname__}"
        opts[k] = v
    models = []
    for name in chain:
        cfg = config.models[name]
        models.append([name, {f: getattr(cfg, f, None) for f in _MODEL_FIELDS}])
    parts: list[Any] = [KEY_FORMAT, method.upper(), path, kind, opts, models]
    ref = options.get("prompt")
    if ref is not None:
        parts.append(["prompt", ref, prompt_sha256(prompts, ref)])
    if guards is not None:
        parts.append(["guard", _guard_identity(guards, config)])
    return hashlib.sha256(_dumps(parts)).digest()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Taken once, at startup: a file edited or a closure value changed while the process runs must not name the old code by
# the new key.
_identities: WeakKeyDictionary[Any, list[Any]] = WeakKeyDictionary()


def _once(identity: Callable[[Any], list[Any]], obj: Any) -> list[Any]:
    try:
        found = _identities.get(obj)
        if found is None:
            found = _identities[obj] = identity(obj)
        return found
    except TypeError:  # no hash or no weak reference
        return identity(obj)


def _file_sha(path: str) -> str | None:
    try:
        return _sha(Path(path).read_bytes())
    except (OSError, ValueError):  # made with exec, typed in a console, or in a zip
        return None


def _code_identity(code: CodeType) -> list[Any]:
    """Code without a source file. No `repr` of nested code: it holds a memory address."""
    consts = [_code_identity(c) if isinstance(c, CodeType) else repr(c) for c in code.co_consts]
    return [_sha(code.co_code), list(code.co_names), consts]


def _value_identity(value: Any, seen: tuple[int, ...] = ()) -> Any:
    """A closure or default value of a custom guard as JSON that is the same on every start: plain data, containers,
    patterns, dataclasses, pydantic models, functions and classes by content. Of any other object only the type is
    used: its `repr` can hold a memory address, which would empty the cache on every start."""
    kind = f"{type(value).__module__}.{type(value).__qualname__}"
    if value is None or isinstance(value, (bool, int, float, complex, str, bytes, bytearray, Decimal, UUID, PurePath,
                                           date, time, timedelta, range)) and not isinstance(value, Enum):
        return [kind, ascii(value)]
    if id(value) in seen:
        return [kind, "cycle"]
    seen = (*seen, id(value))

    def sub(v: Any) -> Any:
        return _value_identity(v, seen)

    if isinstance(value, Enum):
        return [kind, value.name, sub(value.value)]
    if isinstance(value, re.Pattern):
        return [kind, ascii(value.pattern), value.flags]
    if isinstance(value, (list, tuple, deque)):
        return [kind, [sub(v) for v in value]]
    if isinstance(value, (set, frozenset)):
        return [kind, sorted((sub(v) for v in value), key=_dumps)]
    if isinstance(value, (dict, MappingProxyType)):  # not any Mapping: `os.environ` is one
        return [kind, sorted(([sub(k), sub(v)] for k, v in value.items()), key=_dumps)]
    if isinstance(value, partial):
        return [kind, sub(value.func), sub(value.args), sub(value.keywords)]
    if isinstance(value, MethodType):  # the object of a guard that is a method: its attributes are the guard's settings
        return [kind, sub(value.__func__), sub(getattr(value.__self__, "__dict__", None)), sub(value.__self__)]
    if isinstance(value, FunctionType):
        return [kind, _fn_identity(value, seen)]
    if isinstance(value, type):
        return [kind, _class_identity(value)]
    if is_dataclass(value):
        return [kind, [[f.name, sub(getattr(value, f.name, None))] for f in fields(value)]]
    if isinstance(value, BaseModel):
        return [kind, sub(dict(value))]
    return [kind]


def _class_identity(cls: type) -> list[Any]:
    """A class by name and the hash of its module file, so an edited method or validator counts."""
    file = getattr(sys.modules.get(cls.__module__), "__file__", None)
    return [f"{cls.__module__}.{cls.__qualname__}", _file_sha(file) if file else None]


def _fn_identity(fn: Any, seen: tuple[int, ...] = ()) -> list[Any]:
    """A custom guard as its dotted name, the hash of the whole file it is written in (its code and the constants
    beside it; without a file its bytecode), and its default and closure values. Not seen: what it uses from other
    modules, and what it reads from a file, the environment or a service."""
    if not isinstance(fn, FunctionType):
        return [getattr(fn, "__qualname__", type(fn).__qualname__), _value_identity(fn, seen)]
    cells = []
    for name, cell in zip(fn.__code__.co_freevars, fn.__closure__ or (), strict=True):
        try:
            cells.append([name, _value_identity(cell.cell_contents, seen)])
        except ValueError:  # not assigned yet
            cells.append([name, None])
    return [f"{fn.__module__}.{fn.__qualname__}", _file_sha(fn.__code__.co_filename) or _code_identity(fn.__code__),
            _value_identity(fn.__defaults__, seen), _value_identity(fn.__kwdefaults__, seen), cells]


def guard_version(guards: RouteGuards, config: Config) -> str:
    """A short hash of a route's resolved guard settings, so a record tells which policy was in force."""
    return _sha(_dumps(_guard_identity(guards, config)))[:12]


def _guard_identity(guards: RouteGuards, config: Config) -> dict[str, Any]:
    """Everything in a route's resolved guards that can change what the route answers or what reaches the client.
    Blocklists by content hash (never their phrases), schemas by name and JSON Schema hash."""
    def blocklist(bl: Any) -> str | None:
        return None if bl is None else _sha("\n".join(bl.phrases).encode("utf-8", "surrogatepass"))

    from epigram._version import __version__
    from epigram.runtime import guard_seams

    i, o = guards.input, guards.output
    cc = guards.classifier
    model = config.models.get(cc.model) if cc is not None else None
    schema = None
    if o.schema is not None:
        from epigram.guard.schema import json_schema

        schema = [*_once(_class_identity, o.schema), _sha(_dumps(json_schema(o.schema)))]
    return {
        "input": {"pii": i.pii, "detectors": list(i.detectors), "max_chars": i.max_chars,
                  "blocklist": blocklist(i.blocklist), "custom": [_once(_fn_identity, f) for f in i.custom], "mode": i.mode,
                  "hidden_text": i.hidden_text, "injection": i.injection, "moderation": i.moderation},
        "output": {"pii": o.pii, "detectors": list(o.detectors), "blocklist": blocklist(o.blocklist),
                   "schema": schema, "on_fail": [o.on_fail.action, o.on_fail.retries, o.on_fail.model],
                   "custom": [_once(_fn_identity, f) for f in o.custom], "mode": o.mode, "egress": o.egress,
                   "images": o.images, "links": o.links, "link_hosts": o.link_hosts, "leak": o.leak,
                   "moderation": o.moderation, "max_holdback": config.guard.max_holdback_bytes},
        "unsafe_no_guard": guards.unsafe_no_guard,
        "untrusted": [guards.untrusted, guards.untrusted_clean],
        "log_flagged_text": guards.log_flagged_text,
        "classifier": None if cc is None else [cc.model_dump(), {f: getattr(model, f, None) for f in _MODEL_FIELDS}],
        "rules": guard_seams.RULES_VERSION if i.injection != "off" or guards.untrusted != "off" else None,
        "epigram": __version__,
    }


def prompt_sha256(prompts: PromptRegistry | None, ref: str) -> str | None:
    """The file hash of a route's prompt version, or None when it is not loaded (startup refuses that: F408)."""
    if prompts is None:
        return None
    try:
        return prompts.resolve(ref).sha256
    except LookupError:
        return None


class NotKeyable(Exception):
    """A request body holds a value that cannot be read in full. The message names its type, never the value."""


_PROCESS_KEY = secrets.token_bytes(32)  # never stored
_PLAIN = frozenset({type(None), bool, int, float, str})
_SECRETS = (SecretStr, SecretBytes, *([pydantic.Secret] if hasattr(pydantic, "Secret") else []))  # new in 2.7
_BY_REPR = (date, time, timedelta, Decimal, UUID, PurePath, complex, range, IPv4Address, IPv4Interface, IPv4Network,
            IPv6Address, IPv6Interface, IPv6Network)
_BY_STR = (AnyUrl, pydantic_core.Url, pydantic_core.MultiHostUrl)


def body_identity(body: Any) -> tuple[Any, bool]:
    """A parsed `@predict` body as JSON that differs whenever a handler could see a difference, and whether it holds
    something that the JSON of the body hides (then `request_key` must be `private`). Plain values stand for
    themselves, any other value is `[type, content]`. Raises `NotKeyable`."""
    hidden = False

    def attrs(names: dict[str, Any]) -> Any:
        return {k: walk(v) for k, v in names.items()}

    def walk(value: Any) -> Any:
        nonlocal hidden
        cls = type(value)
        if cls in _PLAIN:
            return value
        kind = f"{cls.__module__}.{cls.__qualname__}"
        if isinstance(value, _SECRETS):
            hidden = True
            return [kind, walk(value.get_secret_value())]
        if isinstance(value, File):
            return [kind, value.media_type, value.name, value.sha256]
        if isinstance(value, Tensor):
            return [kind, value.dtype, list(value.shape), _sha(value.data)]
        if isinstance(value, Enum):
            return [kind, value.name, walk(value.value)]
        if isinstance(value, BaseModel):
            hidden = hidden or any(f.exclude or getattr(f, "exclude_if", None) for f in cls.model_fields.values())
            return [kind, attrs(value.__dict__), attrs(value.__pydantic_extra__ or {}),
                    attrs(value.__pydantic_private__ or {}), sorted(value.model_fields_set)]
        if is_dataclass(value) and not isinstance(value, type):
            own = {f.name: getattr(value, f.name) for f in fields(value) if hasattr(value, f.name)}
            return [kind, attrs({**own, **getattr(value, "__dict__", {})})]
        if isinstance(value, _BY_STR):
            return [kind, str(value)]
        if getattr(value, "__dict__", None):  # a subclass of a type below, with attributes of its own
            raise NotKeyable(kind)
        if isinstance(value, (bytes, bytearray)):
            return [kind, _sha(value)]
        if isinstance(value, _BY_REPR):
            return [kind, repr(value)]
        if isinstance(value, re.Pattern):
            return [kind, walk(value.pattern), value.flags]
        if isinstance(value, (list, tuple, deque)):
            return [kind, list(value) if _PLAIN.issuperset(map(type, value)) else [walk(v) for v in value]]
        if isinstance(value, (set, frozenset)):
            return [kind, sorted((walk(v) for v in value), key=_dumps)]
        if isinstance(value, dict):
            if {str}.issuperset(map(type, value)):
                return [kind, attrs(value)]
            return [kind, sorted(([walk(k), walk(v)] for k, v in value.items()), key=_dumps)]
        raise NotKeyable(kind)

    try:
        return walk(body), hidden
    except RecursionError:
        raise NotKeyable("a value nested too deep") from None


def request_key(digest: bytes, request: Any, private: bool = False) -> bytes:
    """SHA-256 over the route digest and the normalized request (a JSON-able value). `private`: keyed with
    `_PROCESS_KEY`, for a request with a value that must not be guessed from the stored key."""
    h = hashlib.sha256(digest)
    h.update(_dumps(request))
    return hmac.digest(_PROCESS_KEY, h.digest(), "sha256") if private else h.digest()


def scope_for(options: CacheOptions, tenant_id: str | None, public: bool) -> str:
    if not options.per_tenant:
        return SHARED_SCOPE
    if public:
        return PUBLIC_SCOPE
    return tenant_id or PUBLIC_SCOPE
