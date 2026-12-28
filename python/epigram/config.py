"""Configuration: epigram.toml, profiles, env overrides, validation."""

from __future__ import annotations

import difflib
import importlib.util
import ipaddress
import logging
import os
import re
import tomllib
import types
import typing
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from epigram.diagnostics import CODES, Diagnostic
from epigram.errors import ConfigError

log = logging.getLogger("epigram.config")

BUILTIN_PROVIDERS = ("openai", "anthropic", "local", "mock", "onnx", "python")
# Providers whose models are priced per token (D16). Custom providers are LLM providers unless protocol = "http".
LLM_PROVIDERS = ("openai", "anthropic", "local", "mock")
# Providers that hold no provider key, so key_source does not apply (F107).
KEYLESS_PROVIDERS = ("local", "mock", "onnx", "python")
PII_DETECTORS = ("email", "phone", "card", "nik", "npwp", "iban", "secret")
PiiKindName = Literal["email", "phone", "card", "nik", "npwp", "iban", "secret"]
# [guard] ranges. Checked in _check_guard so a bad value is F115, not F102.
HOLDBACK_RANGE = (64, 4096)
CLASSIFIER_TIMEOUT_RANGE = (1, 60_000)  # [guard.classifier] timeout_ms
CheckAction = Literal["off", "observe", "block"]
LinkAction = Literal["allow", "observe", "strip", "block"]
CHECK_ACTIONS = ("off", "observe", "block")
# Local models: llama.cpp runs at most 256 sequences at once (epigram::kMaxEngineSeqs). The prefix cache, when on, keeps
# PREFIX_SLOTS prompts, each in a sequence of its own, or what a high max_seqs leaves of the 256, but at least
# MIN_PREFIX_SLOTS. So max_seqs is 1 to 256, or 1 to 248 with prefix_cache on.
MAX_SEQS = 256
PREFIX_SLOTS = 32
MIN_PREFIX_SLOTS = 8
_DURATION = re.compile(r"^[1-9]\d*[smhd]$")  # "30s", "10m", "1h", "7d"
ENV_PREFIX = "EPIGRAM__"
CONFIG_FILE = "epigram.toml"
EDITIONS = ("2026",)  # known editions, oldest first; an edition pins defaults

# One config problem: (diagnostic code or None, message line, hint or None).
_Problem = tuple[str | None, str, str | None]


def _did_you_mean(word: str, choices: typing.Iterable[str]) -> str | None:
    close = difflib.get_close_matches(word, list(choices), n=1, cutoff=0.6)
    return f"did you mean {close[0]!r}?" if close else None


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    host: str = "127.0.0.1"
    port: int = 8000
    drain_seconds: float = 30
    max_body_bytes: int = 1_048_576


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    path: Path = Path("./epigram-data")
    log_retention_days: int = 30
    log_prompts: Literal["off", "redacted", "full"] = "redacted"
    log_media: Literal["off", "meta"] = "meta"


class PiiConfig(BaseModel):
    """``[pii]``: which detectors the PII scanner runs."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    detectors: list[PiiKindName] = list(PII_DETECTORS)
    # No `strictness` key: decision R4 chose strict detection with no switch back to loose.


class GuardClassifierConfig(BaseModel):
    """``[guard.classifier]``: the safety model behind ``moderation`` (decision R6). Problems are F118."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    model: str = Field(min_length=1)  # a [models.*] entry
    format: Literal["qwen3guard", "openai_moderation", "scores"]
    timeout_ms: int = 2000  # 1 to 60000; one check, all parts of a long text together
    on_error: Literal["block", "allow"] = "block"  # "allow" lets unchecked text through (F807)
    strict: bool = False  # qwen3guard: "Controversial" counts as a hit too
    thresholds: dict[str, float] = {}  # per category, for formats with scores


class GuardConfig(BaseModel):
    """``[guard]``: project defaults for input and output guards (decisions R4 and R6).

    Values are range-checked by ``_check_guard`` (code F115) instead of pydantic constraints.
    """

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    input_pii: Literal["mask", "block", "allow"] = "allow"
    input_detectors: list[PiiKindName] = []  # empty: the [pii] detectors
    output_pii: Literal["mask", "block", "allow"] = "mask"
    output_detectors: list[PiiKindName] = ["secret"]
    max_holdback_bytes: int = 512  # 64 to 4096; the streaming PII scanner's hold-back cap
    blocklist_max_phrases: int = 10_000  # at least 1
    mode: Literal["enforce", "observe"] = "enforce"  # "observe": record what would be blocked, block nothing
    hidden_text: Literal["strip", "allow"] = "strip"  # hidden characters in request text and untrusted text
    injection: CheckAction = "observe"  # rules for common injection wording in requests
    untrusted: Literal["off", "observe", "drop", "block"] = "observe"  # what ctx.untrusted does with a flagged item
    moderation: CheckAction | dict[str, CheckAction] = "off"  # one action, or one per category; needs classifier
    images: LinkAction = "strip"  # images in answers from hosts that are not in link_hosts
    links: LinkAction = "observe"  # links, same values
    link_hosts: list[str] = []  # exact hosts, or "*.example.com"
    log_flagged_text: bool = False  # keep the text of blocked and would-be blocked requests in the event log
    classifier: GuardClassifierConfig | None = None

    @field_validator("moderation", mode="before")
    @classmethod
    def _moderation(cls, v: Any) -> Any:
        for action in v.values() if isinstance(v, dict) else (v,):
            if action not in CHECK_ACTIONS:
                raise ValueError('expected "off", "observe" or "block", or a table of those by category')
        return v


class EvalConfig(BaseModel):
    """``[eval]``: defaults for ``epigram eval`` (decision R4)."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    margin: float = Field(0.02, ge=0, le=1)  # candidate may score this far below the baseline
    max_cost_usd: float = Field(1.0, ge=0)  # an eval run stops at this spend
    results_dir: str = Field(".epigram/evals", min_length=1)


class OtlpConfig(BaseModel):
    """``[observe.otlp]``: opt-in trace export (C6). An empty ``endpoint`` means export is off."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    endpoint: str = ""
    headers_env: str = ""  # env var holding "k=v,k2=v2" (C4)
    sample_ratio: float = Field(1.0, ge=0, le=1)
    include_text: bool = False


class ObserveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    max_spans: int = Field(256, ge=1)  # per request; extra spans are counted, not stored
    otlp: OtlpConfig = Field(default_factory=OtlpConfig)


class ByokConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    master_key_env: str = Field("EPIGRAM_MASTER_KEY", min_length=1)
    previous_keys_env: str = Field("EPIGRAM_MASTER_KEY_PREVIOUS", min_length=1)
    cache_ttl_s: float = Field(60, ge=0)  # decrypted keys kept in memory per process


class CacheConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    max_bytes: int = Field(268_435_456, ge=1)
    default_ttl: str = "1h"

    @field_validator("default_ttl")
    @classmethod
    def _ttl(cls, v: str) -> str:
        if not _DURATION.match(v):
            raise ValueError("expected a duration such as '30s', '10m', '1h' or '7d'")
        return v


class JobsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    workers: int = Field(2, ge=1)
    lease_s: float = Field(60, gt=0)
    keep_finished_days: int = Field(7, ge=0)


class WebhookConfig(BaseModel):
    """``[webhooks.<name>]``: an outbound job notification endpoint, chosen by name at submit (never a client URL)."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    url: str = Field(min_length=1)
    secret_env: str = Field(min_length=1)


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    api_key_env: str | None = None
    base_url: str | None = None
    timeout_s: float = 60
    structured_output: bool = False  # the provider supports strict JSON-schema output
    protocol: Literal["openai", "http"] = "openai"  # "http": generic hosted AI API adapter
    auth: str = "bearer"  # "bearer" | "header:<Name>"; used by protocol = "http"

    @field_validator("auth")
    @classmethod
    def _auth(cls, v: str) -> str:
        if v != "bearer" and not (v.startswith("header:") and len(v) > len("header:")):
            raise ValueError("expected 'bearer' or 'header:<Name>'")
        return v


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    provider: str
    name: str | None = None
    # Token prices: required for LLM models (cross-check, F103), not allowed on other kinds (F112).
    price_in_per_mtok: float | None = None
    price_out_per_mtok: float | None = None
    # Optional prompt-cache prices (decision R5); unset: the input price. Only on LLM models (F112).
    price_cache_read_per_mtok: float | None = Field(None, ge=0)
    price_cache_write_per_mtok: float | None = Field(None, ge=0)
    # Per-call and per-unit prices: a non-LLM model needs exactly one form (F112).
    price_per_call: float | None = Field(None, ge=0)
    price_per_unit: float | None = Field(None, ge=0)
    unit: str | None = Field(None, min_length=1)  # a label such as "image"; goes with price_per_unit
    # Units one call may bill, reserved against the budget before the call (units are only known after it).
    max_units_per_call: float = Field(1.0, ge=0)  # goes with price_per_unit (F112 otherwise)
    key_source: Literal["env", "tenant", "tenant_or_env"] = "env"  # F107 on keyless providers
    chars_per_token: float = Field(4.0, ge=0.1)
    fallback: list[str] = []
    max_tokens: int = 1024
    # local only:
    path: Path | None = None
    n_ctx: int = 4096
    max_seqs: int = Field(16, ge=1, le=MAX_SEQS)  # with prefix_cache (and not embedding): at most 248 (F102)
    gpu_layers: int | Literal["auto"] = "auto"
    threads: int | Literal["auto"] = "auto"
    prefix_cache: bool = True
    shared_prefix: bool = False
    embedding: bool = False
    # onnx and python (threads above is shared with local; max_batch and max_wait_ms size the micro-batches of both
    # the ONNX runner and the Python runner):
    onnx_library: str = ""  # onnx only: optional explicit path to the ONNX Runtime shared library
    max_batch: int = Field(32, ge=1)
    max_wait_ms: float = Field(2.0, ge=0)
    # python only:
    entry: str | None = None  # "app.ml.<module>:<Class>"
    pool: Literal["process", "thread"] = "process"
    workers: int = Field(1, ge=1)
    # protocol = "http" providers only:
    endpoint: str | None = None
    request: Literal["json", "raw"] = "json"
    units_field: str | None = None  # dotted path in the response JSON
    # canary; the weight range and the target are cross-checked (F116):
    canary: str = ""  # name of another model entry; empty: no canary
    canary_weight: float = 0.0  # 0.0 to 1.0
    canary_seed: str = ""  # changes which tenants are picked


# [deploy] values end up in ssh and docker commands, so each one has a narrow alphabet here and is quoted there too.
DEPLOY_SERVER = re.compile(r"(?:[A-Za-z_][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*")
DEPLOY_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
DEPLOY_DIR = re.compile(r"(?:~/|/)[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")


class DeployConfig(BaseModel):
    """``[deploy]``: the server `epigram deploy` puts this app on. Settings only: secrets go through `epigram deploy env`."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    server: str = ""  # "user@host" or a Host from ~/.ssh/config; empty: `epigram deploy` asks for it
    name: str = ""  # names the containers and the folder on the server; empty: from the project folder
    port: int = Field(8000, ge=1, le=65535)  # on the server; the container keeps [server] port
    bind: str = "127.0.0.1"  # the server address the port listens on
    data_dir: str = ""  # folder on the server; empty: "~/epigram/<name>"
    platform: Literal["", "linux/amd64", "linux/arm64"] = ""  # empty: what the server's Docker reports
    health_timeout_s: int = Field(60, ge=1, le=3600)

    @field_validator("server")
    @classmethod
    def _server(cls, v: str) -> str:
        if v and not DEPLOY_SERVER.fullmatch(v):
            raise ValueError("expected 'user@host' or a Host name from your ssh config")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if v and not DEPLOY_NAME.fullmatch(v):
            raise ValueError("expected at most 40 lowercase letters, digits and inner dashes")
        return v

    @field_validator("bind")
    @classmethod
    def _bind(cls, v: str) -> str:
        try:
            if "%" in v:
                raise ValueError
            return str(ipaddress.ip_address(v))
        except ValueError:
            raise ValueError("expected an IP address of the server such as '127.0.0.1'") from None

    @field_validator("data_dir")
    @classmethod
    def _data_dir(cls, v: str) -> str:
        if v and (not DEPLOY_DIR.fullmatch(v) or {".", ".."} & set(v.split("/"))):
            raise ValueError("expected a folder such as '~/epigram/my-app' or '/srv/my-app' (letters, digits, '.', '_', '-')")
        return v


class ForbidImport(BaseModel):
    """One team rule, ``[[check.forbid_import]]``: ``module`` must not be imported in files under ``in``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)  # unknown keys are config errors

    module: str
    in_: str = Field(alias="in")  # project-relative path prefix, for example "app/routes"
    message: str


class CheckConfig(BaseModel):
    """``[check]``: project rule settings for `epigram check`. Every disable or severity change is an F802 warning."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    eval: bool = False  # `epigram check --full` also runs the eval suites, on the mock model only

    disable: list[str] = []
    severity: dict[str, Literal["error", "warning", "info"]] = {}
    forbid_import: list[ForbidImport] = []


class LimitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    requests_per_min: int = 60
    tokens_per_min: int = 40_000
    budget_usd_per_day: float | None = 5.0
    budget_usd_per_month: float | None = 100.0


class PolicyConfig(BaseModel):
    """``[policy]``: the secure-by-default policy pack (decision A8). Routes opt out only with ``unsafe_*`` options."""

    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    request_timeout_s: float = Field(120, gt=0)  # whole request, including streaming
    max_input_tokens: int = Field(8000, ge=1)  # estimated with the model's chars_per_token
    max_messages: int = Field(100, ge=1)
    max_output_tokens: int = Field(4096, ge=1)  # caps the decorator and request max_tokens


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys are config errors

    edition: str = EDITIONS[-1]  # missing in epigram.toml: F110 warning, then the newest edition
    server: ServerConfig = Field(default_factory=ServerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    providers: dict[str, ProviderConfig] = {}
    models: dict[str, ModelConfig] = {}
    limits: dict[str, LimitsConfig] = {"default": LimitsConfig()}
    app: dict[str, Any] = {}
    check: CheckConfig = Field(default_factory=CheckConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    pii: PiiConfig = Field(default_factory=PiiConfig)
    guard: GuardConfig = Field(default_factory=GuardConfig)
    eval: EvalConfig = Field(default_factory=EvalConfig)
    observe: ObserveConfig = Field(default_factory=ObserveConfig)
    byok: ByokConfig = Field(default_factory=ByokConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    webhooks: dict[str, WebhookConfig] = {}
    deploy: DeployConfig = Field(default_factory=DeployConfig)
    # [adapters] <port> = "<impl>" (decision A21): the adapter file app/adapters/<port>/<impl>.py that implements the
    # port app/ports/<port>.py. Set per profile with [profile.<name>.adapters].
    adapters: dict[str, str] = {}
    profile: str = "dev"
    root: Path


def _deep_merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    for k, v in over.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = deepcopy(v)
    return out


_SECTIONS: dict[str, type[BaseModel]] = {
    "server": ServerConfig, "storage": StorageConfig, "policy": PolicyConfig, "pii": PiiConfig,
    "guard": GuardConfig, "eval": EvalConfig,
    "observe": ObserveConfig, "byok": ByokConfig, "cache": CacheConfig, "jobs": JobsConfig,
    "deploy": DeployConfig,
}
_TABLES: dict[str, type[BaseModel]] = {
    "providers": ProviderConfig, "models": ModelConfig, "limits": LimitsConfig, "webhooks": WebhookConfig,
}


def _parse_literal(value: str) -> Any:
    try:
        return tomllib.loads(f"v = {value}")["v"]
    except tomllib.TOMLDecodeError:
        return value


def _is_text(ann: Any) -> bool:
    """True for str, Path, a Literal of strings, or a union of those with None."""
    if ann in (str, Path):
        return True
    origin = typing.get_origin(ann)
    if origin is Literal:
        return all(isinstance(a, str) for a in typing.get_args(ann))
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(ann) if a is not type(None)]
        return bool(args) and all(_is_text(a) for a in args)
    return False


def _target_field(parts: list[str]) -> Any:
    """The pydantic field annotation an env path points at, or None when the target is not a known field."""
    if len(parts) == 3 and parts[:2] == ["observe", "otlp"]:
        field = OtlpConfig.model_fields.get(parts[2])
    elif len(parts) == 3 and parts[:2] == ["guard", "classifier"]:
        field = GuardClassifierConfig.model_fields.get(parts[2])
    elif len(parts) == 2 and parts[0] in _SECTIONS:
        field = _SECTIONS[parts[0]].model_fields.get(parts[1])
    elif len(parts) == 3 and parts[0] in _TABLES:
        field = _TABLES[parts[0]].model_fields.get(parts[2])
    else:
        return None
    return field.annotation if field is not None else None


def _env_value(parts: list[str], raw: str) -> Any:
    """Env override value. Rule: a known field typed as text (str, Path, string Literal) gets the raw string;
    any other known field gets the value parsed as a TOML literal (numbers, booleans, arrays, inline tables),
    or the raw string when it does not parse. An unknown target (keys under [app], or a key validation will
    reject) gets a plain int, float or bool when the value is one, otherwise the raw string."""
    ann = _target_field(parts)
    if ann is not None:
        return raw if _is_text(ann) else _parse_literal(raw)
    parsed = _parse_literal(raw)
    return parsed if isinstance(parsed, (bool, int, float)) else raw


def _apply_env(data: dict[str, Any], env: Mapping[str, str], errors: list[_Problem]) -> None:
    for name in sorted(env):
        if not name.startswith(ENV_PREFIX):
            continue
        raw_parts = name[len(ENV_PREFIX):].split("__")
        if len(raw_parts) < 2 or any(not p for p in raw_parts):
            errors.append(("F101", f"env {name}: expected EPIGRAM__SECTION__KEY", None))
            continue
        # Segments match existing keys case-insensitively (an exact match wins); new keys are lowercased.
        parts: list[str] = []
        node: Any = data
        for i, seg in enumerate(raw_parts):
            key = seg.lower()
            if isinstance(node, dict) and seg not in node:
                key = next((k for k in node if isinstance(k, str) and k.lower() == seg.lower()), key)
            elif isinstance(node, dict):
                key = seg
            parts.append(key)
            if i == len(raw_parts) - 1:
                break
            nxt = node.get(key)
            if not isinstance(nxt, dict):
                nxt = {}
                node[key] = nxt
            node = nxt
        node[parts[-1]] = _env_value([p.lower() for p in parts], env[name])


# pydantic error type -> diagnostic code; any other type is a wrong value or type (F102).
_PYDANTIC_CODES = {"extra_forbidden": "F101", "missing": "F103"}


# [pii] and [guard]: a value that is the wrong choice (unknown detector, bad action) is F115; a wrong type stays F102.
_VALUE_ERRORS = {"literal_error", "value_error", "enum"}


def _fmt(prefix: str, exc: ValidationError, model: type[BaseModel]) -> list[_Problem]:
    out: list[_Problem] = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e["loc"])
        code = _PYDANTIC_CODES.get(e["type"], "F102")
        if prefix in ("pii", "guard") and e["type"] in _VALUE_ERRORS:
            code = "F115"
        if prefix == "guard" and e["loc"][:1] == ("classifier",) and (code == "F115" or e["type"] == "missing"):
            code = "F118"
        hint = None
        if code == "F101" and len(e["loc"]) == 1:
            hint = _did_you_mean(str(e["loc"][0]), model.model_fields)
        out.append((code, f"{prefix}{'.' + loc if loc else ''}: {e['msg']}", hint))
    return out


def _check_codes(raw: Any, errors: list[_Problem]) -> None:
    """Codes in [check] disable and severity must be known diagnostic codes (checked on the raw table, so they
    are reported even when another [check] value fails validation)."""
    if not isinstance(raw, dict):
        return
    disable, severity = raw.get("disable"), raw.get("severity")
    lists = (
        ("check.disable", disable if isinstance(disable, list) else []),
        ("check.severity", list(severity) if isinstance(severity, dict) else []),
    )
    for where, code_list in lists:
        for code in code_list:
            if isinstance(code, str) and code not in CODES:
                digits = code.upper().replace("O", "0").replace("I", "1")  # letters that look like digits
                hint = f"did you mean {digits!r}?" if digits in CODES else _did_you_mean(code, CODES)
                errors.append(("F101", f"{where}: unknown diagnostic code {code!r}", hint))


# A port or adapter name is a Python module name: app/ports/<port>.py and app/adapters/<port>/<impl>.py.
ADAPTER_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def _check_adapters(raw: Any, errors: list[_Problem]) -> dict[str, str]:
    """[adapters]: a table of `<port> = "<impl>"` strings, both module names (F102 otherwise)."""
    if not isinstance(raw, dict):
        errors.append(("F102", "adapters: expected a table of <port> = \"<impl>\"", None))
        return {}
    out: dict[str, str] = {}
    for port, impl in raw.items():
        if not ADAPTER_NAME.match(str(port)):
            errors.append(("F102", f"adapters.{port}: a port name is a lowercase module name such as 'payments'",
                           None))
        elif not isinstance(impl, str) or not ADAPTER_NAME.match(impl):
            wanted = f"adapters.{port}: expected the name of a file in app/adapters/{port}/ without '.py', such as \"fake\""
            errors.append(("F102", wanted, None))
        else:
            out[port] = impl
    return out


def _check_guard(raw: Any, raw_models: Any, raw_providers: Any, profile: str, errors: list[_Problem]) -> None:
    """[guard] ranges (F115), the classifier (F118, F410) and what weakens the defaults (F805 to F808), on the raw
    table so they are reported even when another [guard] value fails validation."""
    if not isinstance(raw, dict):
        return

    def whole(v: Any) -> bool:
        return isinstance(v, int) and not isinstance(v, bool)

    hold = raw.get("max_holdback_bytes")
    if whole(hold) and not HOLDBACK_RANGE[0] <= hold <= HOLDBACK_RANGE[1]:
        errors.append((
            "F115", f"guard.max_holdback_bytes: {hold} is outside {HOLDBACK_RANGE[0]} to {HOLDBACK_RANGE[1]}",
            "a span longer than the cap is masked as its kind, so keep the default 512 unless you measured a need",
        ))
    phrases = raw.get("blocklist_max_phrases")
    if whole(phrases) and phrases < 1:
        errors.append(("F115", f"guard.blocklist_max_phrases: {phrases} is below 1", None))
    # F806: the defaults are output_pii = "mask" with the "secret" detector; weaker values are allowed
    # but visible. "block" without "secret" lets a provider key through just like "mask" without it.
    out_pii = raw.get("output_pii", "mask")
    out_det = raw.get("output_detectors", ["secret"])
    if out_pii == "allow":
        errors.append((
            "F806", 'guard.output_pii = "allow": model output is no longer scanned',
            'use "mask" (the default), or keep it and accept that it shows in every check',
        ))
    elif out_pii in ("mask", "block") and isinstance(out_det, list) and "secret" not in out_det:
        errors.append((
            "F806", 'guard.output_detectors does not include "secret": a provider key in model output is not '
                    + ("masked" if out_pii == "mask" else "blocked"),
            'add "secret" to output_detectors',
        ))
    if raw.get("images") == "allow":
        errors.append((
            "F806", 'guard.images = "allow": an answer can make a browser load an image from any site',
            'list the hosts you use in link_hosts and keep "strip" (the default)',
        ))
    if raw.get("hidden_text") == "allow":
        errors.append((
            "F806", 'guard.hidden_text = "allow": hidden characters in requests reach the model',
            'use "strip" (the default)',
        ))
    if raw.get("mode") == "observe" and profile != "dev":
        errors.append((
            "F808",
            f'guard.mode = "observe" in the {profile} profile: guards only record what they would block',
            'use "enforce" once the false positives are handled',
        ))
    hosts = raw.get("link_hosts")
    if isinstance(hosts, list) and hosts and all(isinstance(h, str) for h in hosts):
        from epigram.runtime import guard_seams

        try:
            guard_seams.hosts(hosts)
        except ValueError as exc:
            errors.append(("F115", f"guard.link_hosts: {exc}", 'use exact hosts, or "*.example.com"'))
    _check_classifier(
        raw.get("classifier"), raw.get("moderation", "off"), raw_models if isinstance(raw_models, dict) else {},
        raw_providers if isinstance(raw_providers, dict) else {}, errors,
    )


def _check_classifier(
    raw: Any, moderation: Any, raw_models: dict[str, Any], raw_providers: dict[str, Any], errors: list[_Problem]
) -> None:
    named = [c for c, a in moderation.items() if a != "off"] if isinstance(moderation, dict) else []
    if raw is None:
        if named or moderation in ("observe", "block"):
            errors.append((
                "F410", "guard.moderation is on but there is no [guard.classifier]",
                "add [guard.classifier] with model and format, or set moderation = \"off\"",
            ))
        return
    if not isinstance(raw, dict):
        return
    low, high = CLASSIFIER_TIMEOUT_RANGE
    timeout = raw.get("timeout_ms")
    if isinstance(timeout, int) and not isinstance(timeout, bool) and not low <= timeout <= high:
        errors.append(("F115", f"guard.classifier.timeout_ms: {timeout} is outside {low} to {high}", None))
    if raw.get("on_error") == "allow":
        errors.append((
            "F807", 'guard.classifier.on_error = "allow": text goes through unchecked when the safety model fails',
            'use "block" (the default) where moderation must hold',
        ))
    name, fmt = raw.get("model"), raw.get("format")
    model = raw_models.get(name) if isinstance(name, str) else None
    if isinstance(name, str) and name and not isinstance(model, dict):
        errors.append(("F118", f"guard.classifier.model: unknown model {name!r}", _did_you_mean(name, raw_models)))
    if isinstance(model, dict):
        provider = model.get("provider")
        kind = _model_kind(provider, raw_providers)
        http = isinstance(raw_providers.get(provider), dict) and raw_providers[provider].get("protocol") == "http"
        wanted = {
            "qwen3guard": ("", True),  # below
            "openai_moderation": ('a model on a protocol = "http" provider', http),
            "scores": ('an onnx, python or protocol = "http" model', kind == "other"),
        }.get(fmt if isinstance(fmt, str) else "")
        if wanted is not None and kind is not None and not wanted[1]:
            errors.append(("F118", f"guard.classifier.format {fmt!r} needs {wanted[0]}; {name!r} is not one", None))
        if fmt == "qwen3guard":
            for other in _reachable(name, raw_models):
                where = raw_models[other].get("provider")
                if where is not None and where != "local":
                    msg = (f"guard.classifier.format 'qwen3guard' needs provider = \"local\": the embedded engine holds "
                           f"the reply to a fixed form with a grammar; {other!r} is on provider {where!r}")
                    errors.append(("F118", msg, None))
        for other in _hosted(name, raw_models):  # type: ignore[arg-type]
            if _model_kind(raw_models[other].get("provider"), raw_providers) is None:  # unknown: an error of its own
                continue
            what = f"model {name!r}" if other == name else f"model {other!r}, which can answer for {name!r},"
            errors.append((
                "F805", f"guard.classifier: {what} is hosted, so the text it checks leaves the process",
                "use local or Python models, fallbacks and canary included, if the text must stay here",
            ))
    if fmt not in ("qwen3guard", "openai_moderation", "scores"):
        return
    from epigram.runtime import guard_seams

    if named:
        known = guard_seams.FORMATS[fmt]
        for cat in named:
            if cat not in known:
                errors.append(("F410", f"guard.moderation: format {fmt!r} cannot detect {cat!r}",
                               f"it detects {', '.join(sorted(known))}"))
    # One key at a time, so the message names the one the classifier refuses. A wrong type is reported by the model.
    thresholds = raw.get("thresholds")
    tried = {"thresholds": thresholds if isinstance(thresholds, dict) else {}, "strict": raw.get("strict") is True}
    for key, value in tried.items():
        try:
            guard_seams.Classifier(fmt, **{key: value})
        except ValueError as exc:
            errors.append(("F118", f"guard.classifier.{key}: {exc}", None))


def _reachable(name: str, raw_models: dict[str, Any]) -> list[str]:
    """The model and every model that can answer for it: fallbacks and canaries, and theirs."""
    seen: list[str] = []
    todo = [name]
    while todo:
        n = todo.pop(0)
        m = raw_models.get(n)
        if n in seen or not isinstance(m, dict):
            continue
        seen.append(n)
        more = m.get("fallback")
        todo += [x for x in (*(more if isinstance(more, list) else ()), m.get("canary")) if isinstance(x, str)]
    return seen


def _hosted(name: str, raw_models: dict[str, Any]) -> list[str]:
    """The models that can answer for ``name`` and run outside the process."""
    return [n for n in _reachable(name, raw_models)
            if isinstance(p := raw_models[n].get("provider"), str) and p not in KEYLESS_PROVIDERS]


def hosted_classifiers(config: Config) -> list[str]:
    """The hosted models that can answer for the guard classifier: itself, its fallbacks and canary (F805). For
    `epigram doctor` and the risk ledger; not public API."""
    cc = config.guard.classifier
    raw = {n: {"provider": m.provider, "fallback": m.fallback, "canary": m.canary} for n, m in config.models.items()}
    return _hosted(cc.model, raw) if cc is not None else []


def _check_canaries(raw_models: dict[str, Any], raw_providers: dict[str, Any], errors: list[_Problem]) -> None:
    """F116: a canary must name another model of the same kind, must not itself have a canary, and its weight
    must be from 0 to 1."""
    for mname, m in raw_models.items():
        if not isinstance(m, dict):
            continue
        weight = m.get("canary_weight")
        if isinstance(weight, (int, float)) and not isinstance(weight, bool) and not 0 <= weight <= 1:
            errors.append(("F116", f"models.{mname}.canary_weight: {weight} is outside 0 to 1", None))
        target = m.get("canary")
        if not isinstance(target, str) or not target:
            continue
        where = f"models.{mname}.canary"
        other = raw_models.get(target)
        if target == mname:
            errors.append(("F116", f"{where}: a model cannot be its own canary", None))
        elif not isinstance(other, dict):
            errors.append(("F116", f"{where}: unknown model {target!r}", _did_you_mean(target, raw_models)))
        else:
            if other.get("canary"):
                errors.append((
                    "F116", f"{where}: {target!r} has a canary of its own (a canary of a canary)",
                    "point the canary at a model that has none",
                ))
            kind_a = _model_kind(m.get("provider"), raw_providers)
            kind_b = _model_kind(other.get("provider"), raw_providers)
            if kind_a is not None and kind_b is not None and kind_a != kind_b:
                errors.append(("F116", f"{where}: {target!r} is a different kind of model ({kind_b} vs {kind_a})", None))


def _module_available(name: str) -> bool:
    """True when the top-level module can be imported (looked up, not imported)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _model_kind(provider: Any, raw_providers: dict[str, Any]) -> Literal["llm", "other"] | None:
    """Pricing kind of a model: token-priced LLM, or per-call/per-unit (onnx, python, protocol = "http").
    None when the provider is unknown (reported as F105)."""
    if provider in LLM_PROVIDERS:
        return "llm"
    if provider in ("onnx", "python"):
        return "other"
    p = raw_providers.get(provider) if isinstance(provider, str) else None
    if isinstance(p, dict):
        return "other" if p.get("protocol") == "http" else "llm"
    return None


_TOKEN_PRICE_KEYS = ("price_in_per_mtok", "price_out_per_mtok", "price_cache_read_per_mtok", "price_cache_write_per_mtok")


def _check_pricing(mname: str, m: dict[str, Any], kind: str, errors: list[_Problem]) -> None:
    where = f"models.{mname}"
    token = [k for k in _TOKEN_PRICE_KEYS if m.get(k) is not None]
    other = [k for k in ("price_per_call", "price_per_unit", "unit", "max_units_per_call") if m.get(k) is not None]
    if kind == "llm":
        for k in ("price_in_per_mtok", "price_out_per_mtok"):
            if m.get(k) is None:
                errors.append(("F103", f"{where}: LLM model requires '{k}'", None))
        if other:
            errors.append((
                "F112", f"{where}: {', '.join(other)} not allowed on an LLM model (priced per token)",
                "remove them, or use price_in_per_mtok and price_out_per_mtok",
            ))
        return
    if token:
        errors.append((
            "F112", f"{where}: {', '.join(token)} not allowed on a non-LLM model",
            "use price_per_call, or price_per_unit with unit",
        ))
    has_call, has_unit = m.get("price_per_call") is not None, m.get("price_per_unit") is not None
    if has_call and has_unit:
        errors.append(("F112", f"{where}: price_per_call and price_per_unit are mixed", "set exactly one pricing form"))
    elif not has_call and not has_unit:
        errors.append((
            "F112", f"{where}: no price (set price_per_call, or price_per_unit with unit)", "use 0 for free models"
        ))
    elif has_unit and m.get("unit") is None:
        errors.append(("F103", f"{where}: price_per_unit requires 'unit'", "for example unit = \"image\""))
    elif has_call and m.get("unit") is not None:
        errors.append(("F112", f"{where}: unit goes with price_per_unit, not price_per_call", None))
    if has_call and m.get("max_units_per_call") is not None:
        errors.append(("F112", f"{where}: max_units_per_call goes with price_per_unit, not price_per_call", None))


def _cross_checks(
    raw_models: dict[str, Any],
    raw_providers: dict[str, Any],
    raw_byok: Any,
    raw_webhooks: Any,
    env: Mapping[str, str],
    errors: list[_Problem],
) -> None:
    names = set(raw_models)
    tenant_models: list[str] = []
    for mname, m in raw_models.items():
        if not isinstance(m, dict):
            continue
        provider = m.get("provider")
        if isinstance(provider, str) and provider not in BUILTIN_PROVIDERS and provider not in raw_providers:
            errors.append((
                "F105",
                f"models.{mname}.provider: unknown provider {provider!r} (not built-in, no [providers.{provider}])",
                _did_you_mean(provider, [*BUILTIN_PROVIDERS, *raw_providers]),
            ))
        if provider == "local" and not m.get("path"):
            errors.append(("F103", f"models.{mname}: provider 'local' requires 'path'", None))
        seqs = m.get("max_seqs")
        if (
            provider == "local" and isinstance(seqs, int) and not isinstance(seqs, bool) and seqs <= MAX_SEQS
            and m.get("prefix_cache", True) is True and m.get("embedding", False) is not True
            and seqs + MIN_PREFIX_SLOTS > MAX_SEQS
        ):
            msg = f"models.{mname}.max_seqs: {seqs} plus {MIN_PREFIX_SLOTS} prefix cache slots is over {MAX_SEQS}"
            errors.append(("F102", msg, f"use max_seqs <= {MAX_SEQS - MIN_PREFIX_SLOTS}, or prefix_cache = false"))
        if provider == "onnx" and not m.get("path"):
            errors.append(("F103", f"models.{mname}: provider 'onnx' requires 'path'", None))
        if provider == "python":
            entry = m.get("entry")
            if not entry:
                errors.append(("F103", f"models.{mname}: provider 'python' requires 'entry'", None))
            elif not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*", entry):
                errors.append((
                    "F102", f"models.{mname}.entry: expected 'module.path:ClassName'", 'for example "app.ml.churn:ChurnModel"'
                ))
        kind = _model_kind(provider, raw_providers)
        is_http = (
            isinstance(provider, str) and isinstance(raw_providers.get(provider), dict)
            and raw_providers[provider].get("protocol") == "http"
        )
        if is_http and not m.get("endpoint"):
            errors.append(("F103", f"models.{mname}: model on a protocol = \"http\" provider requires 'endpoint'", None))
        if kind is not None:
            _check_pricing(mname, m, kind, errors)
        if "key_source" in m and provider in KEYLESS_PROVIDERS:
            errors.append((
                "F107", f"models.{mname}.key_source: provider {provider!r} has no provider key", "remove key_source"
            ))
        elif m.get("key_source") in ("tenant", "tenant_or_env"):
            tenant_models.append(mname)
        hosted = provider in ("openai", "anthropic") or (
            kind == "llm" and isinstance(provider, str) and provider in raw_providers and provider not in BUILTIN_PROVIDERS
        )
        if hosted and not m.get("name"):
            errors.append(("F103", f"models.{mname}: hosted model requires 'name'", None))
        fb = m.get("fallback", [])
        if isinstance(fb, list):
            for f in fb:
                # Non-string items are reported by validation (fallback: list[str]); skip them here.
                if isinstance(f, str) and f not in names:
                    errors.append(("F104", f"models.{mname}.fallback: unknown model {f!r}", _did_you_mean(f, names)))
        if provider == "onnx" and not m.get("onnx_library") and not _module_available("onnxruntime"):
            errors.append((
                "F113", f"models.{mname}: ONNX Runtime is not installed",
                "install it with `pip install epigram[onnx]`, or set onnx_library",
            ))
    _tenant_key_checks(raw_models, tenant_models, raw_byok, env, errors)
    _mixed_key_sources(raw_models, raw_providers, errors)
    if isinstance(raw_webhooks, dict):
        for wname, w in raw_webhooks.items():
            var = w.get("secret_env") if isinstance(w, dict) else None
            if isinstance(var, str) and var and not env.get(var):
                errors.append((
                    "F114", f"webhooks.{wname}.secret_env: environment variable {var} is not set",
                    "set it before starting the server: an app with a job does not start without it",
                ))
    _check_canaries(raw_models, raw_providers, errors)
    # cycles: DFS over the fallback graph
    graph = {
        n: [f for f in (m.get("fallback") or []) if isinstance(f, str) and f in names]
        for n, m in raw_models.items()
        if isinstance(m, dict) and isinstance(m.get("fallback", []), list)
    }
    state: dict[str, int] = {}
    reported: set[frozenset[str]] = set()

    def visit(n: str, stack: list[str]) -> None:
        state[n] = 1
        stack.append(n)
        for nxt in graph.get(n, []):
            if state.get(nxt) == 1:
                cyc = stack[stack.index(nxt):]
                key = frozenset(cyc)
                if key not in reported:
                    reported.add(key)
                    errors.append((None, "models: fallback cycle " + " -> ".join([*cyc, nxt]), None))
            elif nxt not in state:
                visit(nxt, stack)
        stack.pop()
        state[n] = 2

    for n in graph:
        if n not in state:
            visit(n, [])


def _tenant_key_checks(
    raw_models: dict[str, Any], tenant_models: list[str], raw_byok: Any, env: Mapping[str, str], errors: list[_Problem]
) -> None:
    if not tenant_models:
        return
    var = raw_byok.get("master_key_env") if isinstance(raw_byok, dict) else None
    var = var if isinstance(var, str) and var else "EPIGRAM_MASTER_KEY"
    listed = ", ".join(tenant_models)
    if not env.get(var):
        errors.append((
            "F108", f"tenant keys are used by {listed} but environment variable {var} is not set",
            "set it to a base64 32-byte key; startup fails without it",
        ))
    if not _module_available("cryptography"):
        errors.append((
            "F113", f"tenant keys are used by {listed} but the 'cryptography' package is not installed",
            "install it with `pip install epigram[byok]`",
        ))


def _mixed_key_sources(raw_models: dict[str, Any], raw_providers: dict[str, Any], errors: list[_Problem]) -> None:
    """F109: a model and the models its fallback chain can reach use different key sources."""

    def source(m: Any) -> str | None:
        if not isinstance(m, dict) or m.get("provider") in KEYLESS_PROVIDERS:
            return None  # a model without a provider key cannot move cost between tenant and app
        if _model_kind(m.get("provider"), raw_providers) is None:
            return None
        value = m.get("key_source", "env")
        return value if value in ("env", "tenant", "tenant_or_env") else None

    for root, m in raw_models.items():
        if not isinstance(m, dict) or not m.get("fallback"):
            continue
        seen, todo = {root}, [root]
        while todo:
            cur = raw_models.get(todo.pop())
            fb = cur.get("fallback") if isinstance(cur, dict) else None
            for f in fb if isinstance(fb, list) else []:
                if isinstance(f, str) and f in raw_models and f not in seen:
                    seen.add(f)
                    todo.append(f)
        sources = {s for n in seen if (s := source(raw_models[n])) is not None}
        if len(sources) > 1:
            errors.append((
                "F109", f"models.{root}.fallback: chain mixes key sources ({', '.join(sorted(sources))})",
                "use one key_source across the chain, or accept that cost moves between tenant and app",
            ))


def _load(
    root: Path, profile: str | None, env: Mapping[str, str] | None
) -> tuple[Config | None, list[_Problem], list[_Problem], bool]:
    """Validate epigram.toml: (config or None when there are errors, every error, every warning, edition missing).

    A TOML syntax error or an unreadable file raises ConfigError here, as it does from load_config.
    """
    root = Path(root)
    env = os.environ if env is None else env
    errors: list[_Problem] = []

    path = root / CONFIG_FILE
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError, RecursionError) as exc:
            raise ConfigError(f"{path}: {exc}") from exc

    chosen = profile or env.get("EPIGRAM_PROFILE") or "dev"
    profiles = data.pop("profile", {})
    if isinstance(profiles, dict) and isinstance(profiles.get(chosen), dict):
        data = _deep_merge(data, profiles[chosen])

    _apply_env(data, env, errors)

    known = {
        "edition", "server", "storage", "providers", "models", "limits", "app", "check", "policy",
        "pii", "guard", "eval", "observe", "byok", "cache", "jobs", "webhooks", "adapters",
        "deploy",
    }
    for key in data:
        if key not in known:
            errors.append((
                "F101", f"{key}: unknown section (expected one of {', '.join(sorted(known))})", _did_you_mean(key, known)
            ))

    edition = data.get("edition")
    edition_missing = edition is None
    if edition is None:
        edition = EDITIONS[-1]
    elif not isinstance(edition, str):
        errors.append(("F102", f"edition: expected a string such as {EDITIONS[-1]!r}", None))
    elif edition not in EDITIONS:
        errors.append((
            "F111", f"edition: unknown edition {edition!r} (known: {', '.join(EDITIONS)})",
            "use a known edition, or upgrade epigram",
        ))

    sections: dict[str, Any] = {}

    def validate(model: type[BaseModel], key: str, prefix: str) -> Any:
        try:
            return model.model_validate(data.get(key, {}))
        except ValidationError as exc:
            errors.extend(_fmt(prefix, exc, model))
            return None

    sections["server"] = validate(ServerConfig, "server", "server")
    sections["storage"] = validate(StorageConfig, "storage", "storage")
    sections["check"] = validate(CheckConfig, "check", "check")
    sections["policy"] = validate(PolicyConfig, "policy", "policy")
    sections["pii"] = validate(PiiConfig, "pii", "pii")
    sections["guard"] = validate(GuardConfig, "guard", "guard")
    sections["eval"] = validate(EvalConfig, "eval", "eval")
    sections["observe"] = validate(ObserveConfig, "observe", "observe")
    sections["byok"] = validate(ByokConfig, "byok", "byok")
    sections["cache"] = validate(CacheConfig, "cache", "cache")
    sections["jobs"] = validate(JobsConfig, "jobs", "jobs")
    sections["deploy"] = validate(DeployConfig, "deploy", "deploy")
    _check_codes(data.get("check"), errors)
    _check_guard(data.get("guard"), data.get("models"), data.get("providers"), chosen, errors)

    def validate_map(model: type[BaseModel], key: str) -> dict[str, Any]:
        raw = data.get(key, {})
        if not isinstance(raw, dict):
            errors.append(("F102", f"{key}: expected a table", None))
            return {}
        out = {}
        for name, item in raw.items():
            try:
                out[name] = model.model_validate(item)
            except ValidationError as exc:
                errors.extend(_fmt(f"{key}.{name}", exc, model))
        return out

    providers = validate_map(ProviderConfig, "providers")
    models = validate_map(ModelConfig, "models")
    webhooks = validate_map(WebhookConfig, "webhooks")
    limits = validate_map(LimitsConfig, "limits")
    limits.setdefault("default", LimitsConfig())

    adapters = _check_adapters(data.get("adapters", {}), errors)

    app = data.get("app", {})
    if not isinstance(app, dict):
        errors.append(("F102", "app: expected a table", None))
        app = {}

    raw_models = data.get("models", {})
    raw_providers = data.get("providers", {})
    _cross_checks(
        raw_models if isinstance(raw_models, dict) else {},
        raw_providers if isinstance(raw_providers, dict) else {},
        data.get("byok"),
        data.get("webhooks"),
        env,
        errors,
    )

    # A problem whose code has a warning or info default severity does not stop the load.
    warnings = [p for p in errors if p[0] is not None and CODES[p[0]].severity != "error"]
    errors = [p for p in errors if p not in warnings]
    if errors:
        return None, errors, warnings, edition_missing

    cfg = Config(
        edition=edition,
        server=sections["server"],
        storage=sections["storage"],
        providers=providers,
        models=models,
        limits=limits,
        app=app,
        check=sections["check"],
        policy=sections["policy"],
        pii=sections["pii"],
        guard=sections["guard"],
        eval=sections["eval"],
        observe=sections["observe"],
        byok=sections["byok"],
        cache=sections["cache"],
        jobs=sections["jobs"],
        webhooks=webhooks,
        deploy=sections["deploy"],
        adapters=adapters,
        profile=chosen,
        root=root,
    )
    return cfg, errors, warnings, edition_missing


def _edition_missing() -> Diagnostic:
    return Diagnostic.of(
        "F110", "epigram.toml has no edition; using edition " + EDITIONS[-1], file=CONFIG_FILE,
        hint=f'add edition = "{EDITIONS[-1]}" at the top of epigram.toml',
    )


def load_config(root: Path, profile: str | None = None, env: Mapping[str, str] | None = None) -> Config:
    cfg, errors, warnings, edition_missing = _load(root, profile, env)
    if edition_missing:
        log.warning("%s", _edition_missing().render())
    for code, msg, hint in warnings:
        log.warning("%s", Diagnostic.of(code or _UNCODED, msg, file=CONFIG_FILE, hint=hint).render())
    if errors or cfg is None:
        first = next(((c, m, h) for c, m, h in errors if c is not None), None)
        diagnostic = Diagnostic.of(first[0], first[1], file=CONFIG_FILE, hint=first[2]) if first else None
        raise ConfigError(
            "invalid configuration:\n" + "\n".join(f"  - {m}" for _, m, _ in errors), diagnostic=diagnostic
        )
    return cfg


# A config problem without its own code (a fallback cycle, a TOML syntax error) is reported by `epigram check` as
# F102, the code for a value that fails validation.
_UNCODED = "F102"


def _config_diagnostics(
    root: Path, profile: str | None = None, env: Mapping[str, str] | None = None
) -> tuple[Config | None, list[Diagnostic]]:
    """Every problem in epigram.toml as a Diagnostic (load_config raises with the first one only), and the
    config when there is no error. Used by `epigram check`; not public API."""
    try:
        cfg, errors, warnings, edition_missing = _load(root, profile, env)
    except ConfigError as exc:
        cause = exc.__cause__
        line = getattr(cause, "lineno", None) if isinstance(cause, tomllib.TOMLDecodeError) else None
        return None, [Diagnostic.of(_UNCODED, f"epigram.toml cannot be read: {cause or exc}", file=CONFIG_FILE, line=line)]
    out = [Diagnostic.of(code or _UNCODED, msg, file=CONFIG_FILE, hint=hint) for code, msg, hint in [*errors, *warnings]]
    if edition_missing:
        out.insert(0, _edition_missing())
    return cfg, out
