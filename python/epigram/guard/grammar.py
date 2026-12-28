"""JSON Schema to GBNF for constrained decoding on the local engine.

`compile_schema(schema)` turns a route's JSON Schema (usually `Model.model_json_schema()`) into a llama.cpp GBNF
grammar the engine applies while sampling (`SamplingParams.grammar`). It runs once per schema at startup; results are
cached by the schema's content.

Supported subset: object (`properties`, `required`, `additionalProperties` false or true), array (`items`,
`minItems`, `maxItems`), string (`maxLength`), `enum` and `const`, integer, number, boolean, null, a list of types,
`anyOf`, and local `$ref` into `$defs` or `definitions`. Annotation keywords (`title`, `description`, `default`,
`examples` and similar) are ignored. Everything else, for example `pattern`, `format`, numeric ranges, `minLength`,
`oneOf`, `allOf`, free-form objects and recursive references, raises `UnsupportedSchema` (diagnostic F407) with the
JSON pointer of the offending keyword. Nothing is silently dropped: every output the grammar allows is valid against
the schema, and pydantic validation still runs after generation.

Grammar shape: compact JSON with no whitespace, properties in schema order (bench/spike_grammar measured 100 % valid output
with this shape on the test model). Optional properties may be left out; strings are limited to the characters JSON
allows unescaped plus the JSON escapes; integers have at most 16 digits and numbers at most 16 fraction digits and a
2-digit exponent (a subset of valid JSON numbers, so output stays valid).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from epigram.diagnostics import Diagnostic

__all__ = ["UnsupportedSchema", "compile_schema"]

# Keywords that never change which instances are valid.
_ANNOTATIONS = frozenset({
    "title", "description", "default", "examples", "$comment", "deprecated", "readOnly", "writeOnly", "$schema",
})
_DEFS = frozenset({"$defs", "definitions"})
_TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
# Keywords each type form accepts besides annotations and `type`.
_TYPE_KEYWORDS: dict[str, frozenset[str]] = {
    "object": frozenset({"properties", "required", "additionalProperties"}),
    "array": frozenset({"items", "minItems", "maxItems"}),
    "string": frozenset({"maxLength"}),
    "integer": frozenset(),
    "number": frozenset(),
    "boolean": frozenset(),
    "null": frozenset(),
}
_ALL_TYPE_KEYWORDS = frozenset().union(*_TYPE_KEYWORDS.values())

# Shared primitive rules, added to the grammar only when used.
_PRIMITIVES: dict[str, str] = {
    # One code point: unescaped (JSON's allowed range minus DEL) or a JSON escape. \u escapes of UTF-16 surrogates
    # are left out: a lone one is invalid JSON for pydantic.
    "char": r'[^"\\\x7F\x00-\x1F] | "\\" (["\\/bfnrt] | "u" ([0-9a-cA-CefEF] [0-9a-fA-F]{3} | [dD] [0-7] [0-9a-fA-F]{2}))',
    "string": r'"\"" char* "\""',
    "integer": r'"-"? ("0" | [1-9] [0-9]{0,15})',
    "number": r'"-"? ("0" | [1-9] [0-9]{0,15}) ("." [0-9]{1,16})? ([eE] [-+]? [0-9]{1,2})?',
    "boolean": r'"true" | "false"',
}
_PRIMITIVE_DEPS = {"string": ("char",)}
_NAME_OK = re.compile(r"[^a-zA-Z0-9-]+")
_WORD = re.compile(r"^[a-zA-Z0-9-]+$")


class UnsupportedSchema(ValueError):
    """The schema uses a JSON Schema feature the local grammar compiler does not support (F407).

    `pointer` is the JSON pointer of the offending keyword, for example `#/properties/email/format`."""

    code = "F407"

    def __init__(self, pointer: str, reason: str):
        self.pointer = pointer
        self.reason = reason
        super().__init__(f"F407: {pointer}: {reason}")

    def diagnostic(self, *, file: str | None = None, line: int | None = None) -> Diagnostic:
        return Diagnostic.of(
            "F407", f"schema feature not supported for local constrained decoding at {self.pointer}: {self.reason}",
            file=file, line=line,
            hint="remove the keyword, or use a hosted model with structured output for this route",
        )


def compile_schema(schema: dict[str, Any]) -> str:
    """GBNF grammar (root rule `root`) whose every match is a JSON document valid against `schema`.

    Raises `UnsupportedSchema` (F407) for features outside the supported subset. Cached by the schema's content
    (property order included, since it fixes the key order of the output)."""
    if not isinstance(schema, dict):
        raise UnsupportedSchema("#", "a schema must be a JSON object")
    try:
        canonical = json.dumps(schema, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise UnsupportedSchema("#", f"schema is not JSON-serializable: {exc}") from None
    return _compile_canonical(canonical)


@lru_cache(maxsize=256)
def _compile_canonical(canonical: str) -> str:
    return _Compiler(json.loads(canonical)).run()


def _lit(text: str) -> str:
    """GBNF string literal matching `text` exactly."""
    out = ['"']
    for ch in text:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif o < 0x20 or o == 0x7F:
            out.append(f"\\x{o:02X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _atom(expr: str) -> str:
    """`expr` as one unit for repetition or sequence."""
    if _WORD.match(expr):
        return expr
    if expr.startswith('"') and expr.endswith('"') and _is_single_literal(expr):
        return expr
    return f"({expr})"


def _is_single_literal(expr: str) -> bool:
    i = 1
    while i < len(expr) - 1:
        if expr[i] == "\\":
            i += 2
            continue
        if expr[i] == '"':
            return False
        i += 1
    return i == len(expr) - 1


def _matches_type(value: Any, t: str) -> bool:
    if t == "null":
        return value is None
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "string":
        return isinstance(value, str)
    if t == "array":
        return isinstance(value, list)
    if t == "object":
        return isinstance(value, dict)
    return False


def _escape_pointer(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


class _Compiler:
    def __init__(self, root: dict[str, Any]):
        self.root = root
        self.rules: dict[str, str] = {}      # name -> body, in emission order
        self.bodies: dict[str, str] = {}     # body -> name (dedupe)
        self.ref_rules: dict[str, str] = {}  # "$ref" value -> rule name
        self.ref_stack: list[str] = []
        self.used_primitives: set[str] = set()
        self.counter = 0

    def run(self) -> str:
        self.ref_stack.append("#")  # a reference to the whole schema is recursion
        expr = self.visit(self.root, "#")
        lines = [f"root ::= {expr}"]
        for name in ("char", "string", "integer", "number", "boolean"):
            if name in self.used_primitives:
                lines.append(f"{name} ::= {_PRIMITIVES[name]}")
        lines.extend(f"{name} ::= {body}" for name, body in self.rules.items())
        return "\n".join(lines) + "\n"

    # -- rules ------------------------------------------------------------
    def primitive(self, name: str) -> str:
        self.used_primitives.add(name)
        self.used_primitives.update(_PRIMITIVE_DEPS.get(name, ()))
        return name

    def add_rule(self, base: str, body: str) -> str:
        existing = self.bodies.get(body)
        if existing is not None:
            return existing
        base = _NAME_OK.sub("-", base).strip("-") or "r"
        name = base
        while name in self.rules or name in _PRIMITIVES or name == "root":
            self.counter += 1
            name = f"{base}-{self.counter}"
        self.rules[name] = body
        self.bodies[body] = name
        return name

    # -- schemas ----------------------------------------------------------
    def visit(self, schema: Any, ptr: str) -> str:
        if schema is True or schema == {}:
            raise UnsupportedSchema(ptr, "an unconstrained value (any JSON) is not supported")
        if not isinstance(schema, dict):
            raise UnsupportedSchema(ptr, "a schema must be a JSON object")
        keys = set(schema) - _ANNOTATIONS - _DEFS
        if ptr != "#":
            for d in _DEFS & set(schema):
                if not isinstance(schema[d], dict):
                    raise UnsupportedSchema(f"{ptr}/{d}", "must be an object")

        if "$ref" in keys:
            self.only(schema, keys - {"$ref"}, ptr, "next to $ref")
            return self.ref(schema["$ref"], f"{ptr}/$ref")
        if "anyOf" in keys:
            self.only(schema, keys - {"anyOf"}, ptr, "next to anyOf")
            branches = schema["anyOf"]
            if not isinstance(branches, list) or not branches:
                raise UnsupportedSchema(f"{ptr}/anyOf", "must be a non-empty array")
            alts = [self.visit(b, f"{ptr}/anyOf/{i}") for i, b in enumerate(branches)]
            return " | ".join(dict.fromkeys(alts))
        if "enum" in keys or "const" in keys:
            return self.literals(schema, keys, ptr)

        unknown = keys - {"type"} - _ALL_TYPE_KEYWORDS
        if unknown:
            k = min(unknown)
            raise UnsupportedSchema(f"{ptr}/{_escape_pointer(k)}", f"keyword {k!r} is not supported")
        types = self.types(schema, ptr)
        if types is None:
            raise UnsupportedSchema(ptr, "a schema needs a type, enum, const, anyOf or $ref")
        alts = [self.typed(t, schema, ptr) for t in types]
        return " | ".join(dict.fromkeys(alts))

    def only(self, schema: dict[str, Any], extra: set[str], ptr: str, where: str) -> None:
        if extra:
            k = min(extra)
            raise UnsupportedSchema(f"{ptr}/{_escape_pointer(k)}", f"keyword {k!r} {where} is not supported")

    def types(self, schema: dict[str, Any], ptr: str) -> list[str] | None:
        if "type" not in schema:
            return None
        t = schema["type"]
        items = t if isinstance(t, list) else [t]
        if not items:
            raise UnsupportedSchema(f"{ptr}/type", "must not be empty")
        for x in items:
            if x not in _TYPES:
                raise UnsupportedSchema(f"{ptr}/type", f"unknown type {x!r}")
        return list(dict.fromkeys(items))

    def literals(self, schema: dict[str, Any], keys: set[str], ptr: str) -> str:
        allowed = {"enum", "const", "type", "maxLength"}
        self.only(schema, keys - allowed, ptr, "next to enum or const")
        if "const" in keys:
            values = [schema["const"]]
            where = f"{ptr}/const"
            if "enum" in keys and schema["const"] not in schema["enum"]:
                raise UnsupportedSchema(where, "const is not one of enum")
        else:
            values = schema["enum"]
            where = f"{ptr}/enum"
            if not isinstance(values, list) or not values:
                raise UnsupportedSchema(where, "must be a non-empty array")
        types = self.types(schema, ptr)
        max_len = self.int_keyword(schema, "maxLength", ptr) if "maxLength" in keys else None
        kept: list[str] = []
        for v in values:
            if types is not None and not any(_matches_type(v, t) for t in types):
                continue
            if max_len is not None and isinstance(v, str) and len(v) > max_len:
                continue
            try:
                kept.append(_lit(_json_text(v)))
            except ValueError:
                raise UnsupportedSchema(where, "values must be finite JSON") from None
        if not kept:
            raise UnsupportedSchema(where, "no value satisfies the other keywords")
        return " | ".join(dict.fromkeys(kept))

    def int_keyword(self, schema: dict[str, Any], key: str, ptr: str) -> int:
        v = schema[key]
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise UnsupportedSchema(f"{ptr}/{key}", "must be a non-negative integer")
        return v

    def typed(self, t: str, schema: dict[str, Any], ptr: str) -> str:
        if t == "null":
            return '"null"'
        if t in ("integer", "number", "boolean"):
            return self.primitive(t)
        if t == "string":
            if "maxLength" in schema:
                n = self.int_keyword(schema, "maxLength", ptr)
                self.primitive("char")
                return self.add_rule(f"string-max-{n}", f'"\\"" char{{0,{n}}} "\\""')
            return self.primitive("string")
        if t == "array":
            return self.array(schema, ptr)
        return self.object(schema, ptr)

    def array(self, schema: dict[str, Any], ptr: str) -> str:
        if "items" not in schema:
            raise UnsupportedSchema(ptr, "an array needs items (arrays of any value are not supported)")
        item = _atom(self.visit(schema["items"], f"{ptr}/items"))
        lo = self.int_keyword(schema, "minItems", ptr) if "minItems" in schema else 0
        hi = self.int_keyword(schema, "maxItems", ptr) if "maxItems" in schema else None
        if hi is not None and hi < lo:
            raise UnsupportedSchema(f"{ptr}/maxItems", "maxItems is below minItems")
        if hi == 0:
            return '"[" "]"'
        if lo == 0:
            rest = "*" if hi is None else f"{{0,{hi - 1}}}"
            body = f'"[" ({item} ("," {item}){rest})? "]"'
        else:
            rest = f"{{{lo - 1},}}" if hi is None else f"{{{lo - 1},{hi - 1}}}"
            body = f'"[" {item} ("," {item}){rest} "]"'
        return self.add_rule("array", body)

    def object(self, schema: dict[str, Any], ptr: str) -> str:
        props = schema.get("properties", {})
        if not isinstance(props, dict):
            raise UnsupportedSchema(f"{ptr}/properties", "must be an object")
        extra = schema.get("additionalProperties", True)
        if not isinstance(extra, bool):
            raise UnsupportedSchema(f"{ptr}/additionalProperties",
                                    "only true or false is supported (no schema for extra properties)")
        if not props and extra:
            raise UnsupportedSchema(ptr, "a free-form object (no properties) is not supported")
        required = schema.get("required", [])
        if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
            raise UnsupportedSchema(f"{ptr}/required", "must be an array of strings")
        for r in required:
            if r not in props:
                raise UnsupportedSchema(f"{ptr}/required", f"required property {r!r} is not in properties")
        if not props:
            return '"{" "}"'
        kvs: list[tuple[str, bool]] = []
        for key, sub in props.items():
            value = _atom(self.visit(sub, f"{ptr}/properties/{_escape_pointer(key)}"))
            kvs.append((f"{_lit(_json_text(key) + ':')} {value}", key in required))
        if all(req for _, req in kvs):
            inner = ' "," '.join(kv for kv, _ in kvs)
            return self.add_rule("object", f'"{{" {inner} "}}"')
        return self.add_rule("object", self.object_with_optional(kvs))

    def object_with_optional(self, kvs: list[tuple[str, bool]]) -> str:
        n = len(kvs)
        self.counter += 1
        base = f"obj{self.counter}"

        # tail(i): items i..n-1, each preceded by a comma; optional ones may be left out.
        tails: dict[int, str] = {}

        def tail(i: int) -> str:
            if i >= n:
                return ""
            if i not in tails:
                parts = []
                for kv, req in kvs[i:]:
                    parts.append(f'"," {kv}' if req else f'("," {kv})?')
                tails[i] = self.add_rule(f"{base}-tail-{i}", " ".join(parts))
            return tails[i]

        first_required = next((i for i, (_, req) in enumerate(kvs) if req), None)
        last_first = first_required if first_required is not None else n - 1
        alts = []
        for k in range(last_first + 1):
            t = tail(k + 1)
            alts.append(f"{kvs[k][0]} {t}".strip())
        alt_text = " | ".join(f"({a})" for a in alts)
        if first_required is None:  # every property optional: the empty object too
            return f'"{{" ({alt_text})? "}}"'
        return f'"{{" ({alt_text}) "}}"'

    def ref(self, ref: Any, ptr: str) -> str:
        if not isinstance(ref, str) or not ref.startswith("#"):
            raise UnsupportedSchema(ptr, "only local references (#/...) are supported")
        if ref in self.ref_stack:
            raise UnsupportedSchema(ptr, f"recursive reference {ref!r} is not supported")
        if ref in self.ref_rules:
            return self.ref_rules[ref]
        target: Any = self.root
        if ref not in ("#", "#/"):
            if not ref.startswith("#/"):
                raise UnsupportedSchema(ptr, "only JSON-pointer references (#/...) are supported")
            for raw in ref[2:].split("/"):
                tok = raw.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or tok not in target:
                    raise UnsupportedSchema(ptr, f"reference {ref!r} does not resolve")
                target = target[tok]
        self.ref_stack.append(ref)
        try:
            expr = self.visit(target, ref)
        finally:
            self.ref_stack.pop()
        name = self.add_rule("def-" + ref.rsplit("/", 1)[-1], expr)
        self.ref_rules[ref] = name
        return name
