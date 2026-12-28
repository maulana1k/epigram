"""Schema output for hosted and local models (decision R5).

A route with ``guard.output(schema=Model)`` asks every model of its chain for JSON that matches the schema, in the
strongest way that model supports, and always validates the answer with pydantic before release (`validate`):

- **Hosted, structured-output mode** (``[providers.<name>] structured_output = true``): `provider_format` gives the
  request fragment the adapter adds to its body. OpenAI-compatible: ``response_format`` with ``type = "json_schema"``
  (``strict`` only when the schema fits the strict subset, see `strict_schema`). Anthropic: ``output_config.format``
  with ``type = "json_schema"`` (Messages API structured outputs, checked against Anthropic's current docs when this
  was written). The schema sent is the route's schema with ``additionalProperties: false`` on every object and the
  keywords those modes reject removed; pydantic still checks the removed keywords afterwards.
- **Local engine**: the GBNF grammar from `epigram.guard.grammar.compile_schema` constrains sampling, and a short
  description of the schema (`describe`) is added to the system message, because with a grammar alone the model never
  sees the field names or meanings.
- **Anything else** (a hosted provider without the flag, the mock model): the schema is put in a system message
  (`instructions`), then validated like the others.

`call_opts` applies the right one of these to one model attempt; `epigram.models.registry.ResolvedModel` calls it for
every model of a fallback chain, so a chain that mixes providers gets each model's own mode. The provider fragment
travels in the private model option ``_format`` (`FORMAT_OPT`), which handlers cannot pass.

Everything here is internal; the public surface is ``guard.output(schema=..., on_fail=...)``.
"""

from __future__ import annotations

import copy
import json
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:  # pragma: no cover
    from epigram.models.base import Model
    from epigram.models.registry import ResolvedModel

__all__ = [
    "FORMAT_OPT",
    "SchemaError",
    "call_opts",
    "describe",
    "instructions",
    "json_schema",
    "provider_format",
    "strict_schema",
    "validate",
]

# The private model option that carries a provider's structured-output request fragment to its adapter.
FORMAT_OPT = "_format"

# Keywords OpenAI strict mode and Anthropic structured outputs do not accept (per their docs); pydantic validation
# after the call still enforces them. Annotation keywords stay (they help the model).
_UNSUPPORTED = frozenset({
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern",
    "minItems", "maxItems", "uniqueItems", "minProperties", "maxProperties",
})
_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]")
# Longest schema description put in a local model's prompt; past it, the description is cut (the grammar still holds).
DESCRIBE_MAX_CHARS = 1500

LOCAL_INSTRUCTION = "Reply with only a JSON value of this shape (fields marked ? are optional):\n{shape}"
HOSTED_INSTRUCTION = (
    "Reply with only a JSON value that matches this JSON Schema. No other text, no code fences.\n{schema}"
)


class SchemaError(ValueError):
    """The answer does not match the route's schema. ``str(err)`` names the failing fields and never quotes the
    answer, so it is safe to log and to send back to the model in a retry."""


# ------------------------------------------------------------------ schema forms


@lru_cache(maxsize=256)
def _schema_of(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), separators=(",", ":"), sort_keys=False)


def json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The route model's JSON Schema (a fresh copy; computed once per model class)."""
    return json.loads(_schema_of(model))


def _clean(node: Any, strict: list[bool]) -> Any:
    """Copy of ``node`` for a structured-output mode: objects closed, unsupported keywords removed. ``strict[0]``
    turns False when an object has optional properties (OpenAI strict mode needs every property required)."""
    if isinstance(node, list):
        return [_clean(x, strict) for x in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in _UNSUPPORTED:
            continue
        if k in ("properties", "$defs", "definitions"):
            out[k] = {name: _clean(sub, strict) for name, sub in v.items()} if isinstance(v, dict) else v
        elif k in ("default", "enum", "const", "examples", "required"):
            out[k] = v  # values, not schemas
        else:
            out[k] = _clean(v, strict)
    is_object = out.get("type") == "object" or "properties" in out
    if is_object:
        extra = out.get("additionalProperties")
        if isinstance(extra, dict) or ("properties" not in out and extra is not False):
            strict[0] = False  # a free-form map cannot be closed without changing what is valid
        else:
            out["additionalProperties"] = False
            props = out.get("properties") or {}
            if set(out.get("required") or ()) != set(props):
                strict[0] = False
    return out


def strict_schema(schema: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """``(schema for a structured-output mode, fits OpenAI's strict subset)``. Every object gets
    ``additionalProperties: false`` (pydantic ignores extra keys by default, so closing objects never rejects an
    answer that would otherwise validate); keywords in `_UNSUPPORTED` are removed. The flag is False when an object
    has optional properties or is a free-form map: OpenAI strict mode needs every property listed in ``required``."""
    flag = [True]
    out = _clean(copy.deepcopy(schema), flag)
    return out, flag[0]


def _name(schema: dict[str, Any]) -> str:
    title = str(schema.get("title") or "output")
    return (_NAME_RE.sub("_", title) or "output")[:64]


# ------------------------------------------------------------------ per model


def _single(model: Model | ResolvedModel) -> Any:
    """A ResolvedModel stands for its first (primary) model."""
    inner = getattr(model, "_models", None)
    return inner[0] if inner else model


def _provider_kind(model: Any) -> str | None:
    """``"openai"``, ``"anthropic"`` or ``"local"`` for the adapters that have a schema mode, else None."""
    from epigram.models.anthropic import AnthropicModel
    from epigram.models.openai_compat import OpenAICompatModel

    if isinstance(model, OpenAICompatModel):
        return "openai"
    if isinstance(model, AnthropicModel):
        return "anthropic"
    cfg = getattr(model, "config", None)
    if cfg is not None and getattr(cfg, "provider", None) == "local":
        return "local"
    return None


def provider_format(model: Model | ResolvedModel, schema: dict[str, Any]) -> dict[str, Any] | None:
    """The request-body fragment that asks ``model`` (a ResolvedModel: its primary model) for JSON matching
    ``schema`` in the provider's structured-output mode, or None when the model has no such mode enabled (the
    provider's ``structured_output`` flag is off, or it is not a hosted chat adapter)."""
    m = _single(model)
    kind = _provider_kind(m)
    if kind not in ("openai", "anthropic") or not getattr(getattr(m, "provider", None), "structured_output", False):
        return None
    sent, strict = strict_schema(schema)
    if kind == "openai":
        return {"response_format": {"type": "json_schema",
                                    "json_schema": {"name": _name(schema), "schema": sent, "strict": strict}}}
    return {"output_config": {"format": {"type": "json_schema", "schema": sent}}}


def is_guaranteed(fmt: dict[str, Any] | None) -> bool:
    """True when the provider fragment makes the provider enforce the schema (OpenAI strict, Anthropic)."""
    if not fmt:
        return False
    if "output_config" in fmt:
        return True
    return bool(fmt.get("response_format", {}).get("json_schema", {}).get("strict"))


def instructions(schema: dict[str, Any]) -> str:
    """The system-message text for a model without a structured-output mode: the full schema, compact."""
    return HOSTED_INSTRUCTION.format(schema=json.dumps(schema, separators=(",", ":"), ensure_ascii=False))


def _ref(schema: dict[str, Any], ref: str) -> dict[str, Any] | None:
    if not ref.startswith("#/"):
        return None
    node: Any = schema
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node if isinstance(node, dict) else None


def _shape(node: Any, root: dict[str, Any], depth: int) -> str:
    if not isinstance(node, dict) or depth > 8:
        return "any"
    if "$ref" in node:
        target = _ref(root, node["$ref"])
        return _shape(target, root, depth + 1) if target is not None else "any"
    if "const" in node:
        return json.dumps(node["const"], ensure_ascii=False)
    if "enum" in node:
        return " | ".join(json.dumps(v, ensure_ascii=False) for v in node["enum"])
    for key in ("anyOf", "oneOf"):
        if key in node:
            return " | ".join(_shape(x, root, depth + 1) for x in node[key])
    t = node.get("type")
    if isinstance(t, list):
        return " | ".join(_shape({**node, "type": x}, root, depth + 1) for x in t)
    if t == "object" or "properties" in node:
        props = node.get("properties") or {}
        if not props:
            return "object"
        req = set(node.get("required") or ())
        parts = []
        for name, sub in props.items():
            mark = "" if name in req else "?"
            desc = sub.get("description") if isinstance(sub, dict) else None
            item = f"{json.dumps(name, ensure_ascii=False)}{mark}: {_shape(sub, root, depth + 1)}"
            if desc:
                item += f" /* {str(desc).strip()[:120]} */"
            parts.append(item)
        return "{" + ", ".join(parts) + "}"
    if t == "array":
        return "[" + _shape(node.get("items", {}), root, depth + 1) + "]"
    if t in ("string", "integer", "number", "boolean", "null"):
        return str(t)
    return "any"


def describe(schema: dict[str, Any]) -> str:
    """A short description of the schema's shape for a local model's prompt: field names, types, enum values,
    optional fields marked ``?``, field descriptions as comments; ``$ref`` resolved. Cut at `DESCRIBE_MAX_CHARS`."""
    text = _shape(schema, schema, 0)
    if len(text) > DESCRIBE_MAX_CHARS:
        text = text[: DESCRIBE_MAX_CHARS - 3] + "..."
    return LOCAL_INSTRUCTION.format(shape=text)


def _with_system(opts: dict[str, Any], text: str) -> dict[str, Any]:
    system = opts.get("system")
    opts["system"] = f"{system}\n\n{text}" if system else text
    return opts


def call_opts(model: Any, schema: dict[str, Any], opts: dict[str, Any]) -> dict[str, Any]:
    """The options of one model attempt on a schema route (a new dict; ``opts`` is not changed):

    - provider structured-output mode: ``_format`` (and the schema in the system message too when the mode is not
      strict, so the model still sees the schema);
    - local model: ``grammar`` (unless the caller passed one) and the short shape description in the system message;
    - otherwise: the schema instructions in the system message.
    """
    out = dict(opts)
    kind = _provider_kind(model)
    if kind == "local":
        from epigram.guard.grammar import compile_schema

        if not out.get("grammar"):
            out["grammar"] = compile_schema(schema)
        return _with_system(out, describe(schema))
    fmt = provider_format(model, schema)
    if fmt is not None:
        out[FORMAT_OPT] = fmt
        return out if is_guaranteed(fmt) else _with_system(out, instructions(schema))
    return _with_system(out, instructions(schema))


# ------------------------------------------------------------------ validation


def validate(model: type[BaseModel], text: str) -> BaseModel:
    """Parse and validate ``text`` (JSON) against ``model``. Raises `SchemaError` naming at most five failing
    fields; the message never contains the answer itself."""
    try:
        return model.model_validate_json(text)
    except ValidationError as exc:
        parts = []
        for e in exc.errors(include_input=False, include_url=False):
            loc = ".".join(str(x) for x in e["loc"])
            parts.append(f"{loc}: {e['msg']}" if loc else str(e["msg"]))
            if len(parts) >= 5:
                break
        raise SchemaError("; ".join(parts) or "invalid JSON") from None
