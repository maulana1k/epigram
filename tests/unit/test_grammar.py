"""JSON Schema to GBNF compiler.

The grammar is checked in two directions with a small GBNF reader below (it understands the subset the compiler
emits): documents sampled at random from the grammar must be valid JSON that pydantic accepts (soundness), and
instances generated from the schema must match the grammar while invalid variants must not. The real llama.cpp parser
reads the same grammars in tests/model/test_constrained.py.
"""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any, ClassVar, Literal

import pytest
from epigram.diagnostics import CODES
from epigram.guard.grammar import UnsupportedSchema, compile_schema
from epigram.models.base import check_opts
from pydantic import BaseModel, ConfigDict, Field, ValidationError

# ---------------------------------------------------------------- a GBNF reader for the compiler's output


class Gbnf:
    """Parses `name ::= body` lines into nodes: ("lit", str), ("cls", negated, [(lo, hi)]), ("ref", name),
    ("seq", [..]), ("alt", [..]), ("rep", node, lo, hi | None)."""

    _ESC: ClassVar[dict[str, str]] = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "[": "[", "]": "]", "/": "/"}

    def __init__(self, text: str):
        self.rules: dict[str, Any] = {}
        for line in text.strip().splitlines():
            name, _, body = line.partition(" ::= ")
            assert re.fullmatch(r"[a-zA-Z0-9-]+", name), line
            self.src, self.i = body, 0
            self.rules[name] = self.alt()
            assert self.i == len(self.src), f"trailing text in {line!r}"
        assert "root" in self.rules

    # -- parser
    def ws(self) -> None:
        while self.i < len(self.src) and self.src[self.i] == " ":
            self.i += 1

    def alt(self) -> Any:
        alts = [self.seq()]
        while self.i < len(self.src) and self.src[self.i] == "|":
            self.i += 1
            alts.append(self.seq())
        return alts[0] if len(alts) == 1 else ("alt", alts)

    def seq(self) -> Any:
        items = []
        while True:
            self.ws()
            if self.i >= len(self.src) or self.src[self.i] in "|)":
                break
            items.append(self.postfix(self.atom()))
        return items[0] if len(items) == 1 else ("seq", items)

    def char(self) -> str:
        c = self.src[self.i]
        if c != "\\":
            self.i += 1
            return c
        e = self.src[self.i + 1]
        if e == "x":
            self.i += 4
            return chr(int(self.src[self.i - 2:self.i], 16))
        self.i += 2
        return self._ESC[e]

    def atom(self) -> Any:
        c = self.src[self.i]
        if c == '"':
            self.i += 1
            out = []
            while self.src[self.i] != '"':
                out.append(self.char())
            self.i += 1
            return ("lit", "".join(out))
        if c == "[":
            self.i += 1
            neg = self.src[self.i] == "^"
            if neg:
                self.i += 1
            ranges = []
            while self.src[self.i] != "]":
                lo = self.char()
                hi = lo
                if self.src[self.i] == "-" and self.src[self.i + 1] != "]":
                    self.i += 1
                    hi = self.char()
                ranges.append((lo, hi))
            self.i += 1
            return ("cls", neg, ranges)
        if c == "(":
            self.i += 1
            node = self.alt()
            assert self.src[self.i] == ")"
            self.i += 1
            return node
        m = re.compile(r"[a-zA-Z0-9-]+").match(self.src, self.i)
        assert m, f"unexpected {self.src[self.i:]!r}"
        self.i = m.end()
        return ("ref", m.group())

    def postfix(self, node: Any) -> Any:
        while self.i < len(self.src):
            c = self.src[self.i]
            if c in "?*+":
                self.i += 1
                node = ("rep", node, 1 if c == "+" else 0, 1 if c == "?" else None)
            elif c == "{":
                m = re.compile(r"\{(\d+)(,(\d*))?\}").match(self.src, self.i)
                assert m
                self.i = m.end()
                lo = int(m.group(1))
                hi = lo if m.group(2) is None else (int(m.group(3)) if m.group(3) else None)
                node = ("rep", node, lo, hi)
            else:
                break
        return node

    # -- regex (the grammars are not recursive, so they are regular)
    def regex(self) -> re.Pattern[str]:
        return re.compile(self._rx(("ref", "root")), re.DOTALL)

    def _rx(self, n: Any) -> str:
        k = n[0]
        if k == "lit":
            return re.escape(n[1])
        if k == "cls":
            body = "".join(re.escape(lo) if lo == hi else f"{re.escape(lo)}-{re.escape(hi)}" for lo, hi in n[2])
            return f"[{'^' if n[1] else ''}{body}]"
        if k == "ref":
            return f"(?:{self._rx(self.rules[n[1]])})"
        if k == "seq":
            return "".join(f"(?:{self._rx(x)})" for x in n[1])
        if k == "alt":
            return "(?:" + "|".join(self._rx(x) for x in n[1]) + ")"
        lo, hi = n[2], n[3]
        q = f"{{{lo},}}" if hi is None else f"{{{lo},{hi}}}"
        return f"(?:{self._rx(n[1])}){q}"

    # -- random documents
    POOL: ClassVar[list[str]] = [*(chr(c) for c in range(0x20, 0x7F)), "\x7f", "\t", "\n", "é", "ß", "漢", "🙂", "\u2028"]

    def sample(self, rnd: random.Random, n: Any = ("ref", "root")) -> str:
        k = n[0]
        if k == "lit":
            return n[1]
        if k == "cls":
            def ok(ch: str) -> bool:
                inside = any(lo <= ch <= hi for lo, hi in n[2])
                return inside != n[1]
            return rnd.choice([c for c in self.POOL if ok(c)])
        if k == "ref":
            return self.sample(rnd, self.rules[n[1]])
        if k == "seq":
            return "".join(self.sample(rnd, x) for x in n[1])
        if k == "alt":
            return self.sample(rnd, rnd.choice(n[1]))
        lo, hi = n[2], n[3]
        count = rnd.randint(lo, lo + 4 if hi is None else hi)
        return "".join(self.sample(rnd, n[1]) for _ in range(count))


# ---------------------------------------------------------------- schemas


class Address(BaseModel):
    model_config = ConfigDict(extra="forbid")
    city: str = Field(max_length=20)
    zip: str | None = None


class Customer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=24)
    age: int
    tier: Literal["free", "pro", "team"]
    tags: list[str] = Field(max_length=3)
    active: bool
    note: str | None = None
    address: Address
    score: float


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    priority: Literal[1, 2, 3]
    kind: Literal["bug"] = "bug"
    labels: list[Literal["ui", "api", "db"]] = Field(min_length=1, max_length=2)
    owner: Address | None = None
    escalate: bool = False


class Optional3(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a: int | None = None
    b: str | None = Field(default=None, max_length=5)
    c: bool = True


class Nested(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Address] = Field(max_length=2)
    matrix: list[list[int]] = Field(max_length=2)
    empty: None = None


MODELS: list[type[BaseModel]] = [Customer, Ticket, Optional3, Nested, Address]


def validates(model: type[BaseModel], text: str) -> bool:
    try:
        model.model_validate_json(text)
    except ValidationError:
        return False
    return True


# ---------------------------------------------------------------- tests


def test_supported_subset():
    g = compile_schema(Customer.model_json_schema())
    gb = Gbnf(g)
    assert g.startswith("root ::= ")
    assert all(re.fullmatch(r"[a-zA-Z0-9-]+", name) for name in gb.rules)
    rx = gb.regex()
    doc = ('{"name":"Ana","age":34,"tier":"pro","tags":["a","b"],"active":true,"address":{"city":"Jakarta"},'
           '"score":1.5}')
    assert rx.fullmatch(doc)
    assert validates(Customer, doc)
    # Every supported keyword by hand, plain JSON Schema (not pydantic).
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "All", "description": "every supported keyword",
        "type": "object", "additionalProperties": False,
        "required": ["s", "e", "c", "i", "n", "b", "z", "arr", "u", "r", "t"],
        "properties": {
            "s": {"type": "string", "maxLength": 3},
            "e": {"enum": ["x", 1, None, True]},
            "c": {"const": "fixed"},
            "i": {"type": "integer", "default": 3, "examples": [1]},
            "n": {"type": "number"},
            "b": {"type": "boolean"},
            "z": {"type": "null"},
            "arr": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 3},
            "u": {"anyOf": [{"type": "string", "maxLength": 2}, {"type": "integer"}]},
            "r": {"$ref": "#/definitions/R"},
            "t": {"type": ["string", "null"], "maxLength": 1},
            "o": {"type": "object", "properties": {"k": {"type": "boolean"}}},
        },
        "definitions": {"R": {"type": "object", "properties": {}, "additionalProperties": False}},
    }
    rx = Gbnf(compile_schema(schema)).regex()
    ok = '{"s":"abc","e":null,"c":"fixed","i":-7,"n":2.5e-3,"b":false,"z":null,"arr":[1,2,3],"u":"hi","r":{},"t":null}'
    assert rx.fullmatch(ok)
    assert rx.fullmatch(ok[:-1] + ',"o":{"k":true}}')
    assert rx.fullmatch(ok[:-1] + ',"o":{}}')
    for bad in (
        ok.replace('"abc"', '"abcd"'),            # maxLength
        ok.replace('"e":null', '"e":"y"'),        # enum
        ok.replace('"fixed"', '"other"'),         # const
        ok.replace('"i":-7', '"i":1.5'),          # integer
        ok.replace("[1,2,3]", "[1]"),             # minItems
        ok.replace("[1,2,3]", "[1,2,3,4]"),       # maxItems
        ok.replace('"u":"hi"', '"u":"hey"'),      # anyOf branch maxLength
        ok.replace('"r":{}', '"r":{"x":1}'),      # additionalProperties false
        ok.replace('"t":null', '"t":"ab"'),       # type list + maxLength
        ok.replace(',"z":null', ""),              # required
        ok.replace('{"s"', '{ "s"'),              # compact form only
    ):
        assert not rx.fullmatch(bad), bad


@pytest.mark.parametrize(("schema", "pointer"), [
    ({"type": "string", "pattern": "^[a-z]+$"}, "#/pattern"),
    ({"type": "object", "properties": {"email": {"type": "string", "format": "email"}}}, "#/properties/email/format"),
    ({"type": "integer", "minimum": 0}, "#/minimum"),
    ({"type": "number", "exclusiveMaximum": 1}, "#/exclusiveMaximum"),
    ({"type": "integer", "multipleOf": 2}, "#/multipleOf"),
    ({"type": "string", "minLength": 1}, "#/minLength"),
    ({"oneOf": [{"type": "string"}, {"type": "integer"}]}, "#/oneOf"),
    ({"allOf": [{"type": "string"}]}, "#/allOf"),
    ({"not": {"type": "string"}}, "#/not"),
    ({"type": "array", "items": {"type": "string"}, "uniqueItems": True}, "#/uniqueItems"),
    ({"type": "array", "prefixItems": [{"type": "string"}], "items": {"type": "string"}}, "#/prefixItems"),
    ({"type": "array"}, "#"),
    ({}, "#"),
    ({"type": "object"}, "#"),
    ({"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": {"type": "string"}},
     "#/additionalProperties"),
    ({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]}, "#/required"),
    ({"type": "object", "properties": {"a": {}}}, "#/properties/a"),
    ({"$ref": "https://example.com/schema.json"}, "#/$ref"),
    ({"$ref": "#/$defs/Missing"}, "#/$ref"),
    ({"$defs": {"N": {"type": "object", "properties": {"next": {"$ref": "#/$defs/N"}}}}, "$ref": "#/$defs/N"},
     "#/$defs/N/properties/next/$ref"),
    ({"type": "object", "properties": {"self": {"$ref": "#"}}}, "#/properties/self/$ref"),
    ({"$ref": "#/$defs/A", "maxLength": 3, "$defs": {"A": {"type": "string"}}}, "#/maxLength"),
    ({"type": "string", "enum": [1, 2]}, "#/enum"),
    ({"type": "string", "contentEncoding": "base64"}, "#/contentEncoding"),
    ({"type": "date"}, "#/type"),
])
def test_f407_pattern(schema, pointer):
    with pytest.raises(UnsupportedSchema) as ei:
        compile_schema(schema)
    err = ei.value
    assert err.code == "F407"
    assert err.pointer == pointer
    assert str(err).startswith(f"F407: {pointer}: ")
    d = err.diagnostic(file="app/routes/x.py", line=3)
    assert d.code == "F407" and d.severity == CODES["F407"].severity == "error"
    assert pointer in d.message and d.file == "app/routes/x.py"


def test_f407_pydantic_features():
    class WithPattern(BaseModel):
        code: str = Field(pattern=r"^[A-Z]{3}$")

    class WithRange(BaseModel):
        n: int = Field(ge=0)

    class Tree(BaseModel):
        children: list[Tree] = []

    class FreeDict(BaseModel):
        meta: dict[str, int]

    for model, pointer in ((WithPattern, "#/properties/code/pattern"), (WithRange, "#/properties/n/minimum"),
                           (FreeDict, "#/properties/meta/additionalProperties")):
        with pytest.raises(UnsupportedSchema) as ei:
            compile_schema(model.model_json_schema())
        assert ei.value.pointer == pointer
    with pytest.raises(UnsupportedSchema, match="recursive"):
        compile_schema(Tree.model_json_schema())


def _instance(schema: dict[str, Any], root: dict[str, Any], rnd: random.Random) -> Any:
    """A random valid instance of a schema in the supported subset."""
    if "$ref" in schema:
        target: Any = root
        for tok in schema["$ref"][2:].split("/"):
            target = target[tok]
        return _instance(target, root, rnd)
    if "anyOf" in schema:
        return _instance(rnd.choice(schema["anyOf"]), root, rnd)
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return rnd.choice(schema["enum"])
    t = schema["type"]
    t = rnd.choice(t) if isinstance(t, list) else t
    if t == "null":
        return None
    if t == "boolean":
        return rnd.random() < 0.5
    if t == "integer":
        return rnd.randint(-10**6, 10**6)
    if t == "number":
        return round(rnd.uniform(-1000, 1000), rnd.randint(0, 6))
    if t == "string":
        n = rnd.randint(0, schema.get("maxLength", 12))
        return "".join(rnd.choice(['a', 'Z', ' ', '"', '\\', '\n', 'é', '漢', '🙂', '/']) for _ in range(n))
    if t == "array":
        lo = schema.get("minItems", 0)
        hi = schema.get("maxItems", lo + 3)
        return [_instance(schema["items"], root, rnd) for _ in range(rnd.randint(lo, hi))]
    out = {}
    for k, sub in schema.get("properties", {}).items():
        if k in schema.get("required", []) or rnd.random() < 0.5:
            out[k] = _instance(sub, root, rnd)
    return out


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_compiled_grammar_accepts_valid_rejects_invalid(model):
    schema = model.model_json_schema()
    gb = Gbnf(compile_schema(schema))
    rx = gb.regex()
    rnd = random.Random(f"t84-{model.__name__}")
    # Soundness: whatever the grammar allows is valid.
    for _ in range(300):
        doc = gb.sample(rnd)
        assert validates(model, doc), doc
        json.loads(doc)
    # Valid instances (compact, schema key order) match; invalid variants do not.
    accepted = 0
    for _ in range(300):
        inst = _instance(schema, schema, rnd)
        text = json.dumps(inst, ensure_ascii=False, separators=(",", ":"))
        assert validates(model, text), text
        assert rx.fullmatch(text), text
        accepted += 1
        for bad in _invalid_variants(inst):
            bad_text = json.dumps(bad, ensure_ascii=False, separators=(",", ":"))
            if not validates(model, bad_text):
                assert not rx.fullmatch(bad_text), bad_text
    assert accepted == 300


def _invalid_variants(inst: Any) -> list[Any]:
    out: list[Any] = [[inst], "text", 3.5]
    if isinstance(inst, dict) and inst:
        for k in inst:
            out.append({kk: v for kk, v in inst.items() if kk != k})            # drop a key
            out.append({**inst, k: {"wrong": [1]}})                             # wrong type
            out.append({**inst, k: "x" * 30})                                   # long string or wrong type
        out.append({**inst, "extra": 1})                                        # unknown key
    return out


def test_cache_by_content_and_order():
    s1 = {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "boolean"}},
          "required": ["a", "b"]}
    s2 = {"type": "object", "properties": {"b": {"type": "boolean"}, "a": {"type": "integer"}},
          "required": ["a", "b"]}
    g1 = compile_schema(s1)
    assert compile_schema(json.loads(json.dumps(s1))) is g1   # same content: cached object
    g2 = compile_schema(s2)
    assert g1 != g2                                           # property order fixes the key order
    assert Gbnf(g1).regex().fullmatch('{"a":1,"b":true}')
    assert Gbnf(g2).regex().fullmatch('{"b":true,"a":1}')


def test_literal_escaping():
    schema = {"type": "object", "additionalProperties": False, "required": ['we"ird\\key', "ctl"],
              "properties": {'we"ird\\key': {"const": 'q"uo\\te\n'}, "ctl": {"enum": ["\x01", "漢🙂"]}}}
    rx = Gbnf(compile_schema(schema)).regex()
    for ctl in ("\x01", "漢🙂"):
        doc = json.dumps({'we"ird\\key': 'q"uo\\te\n', "ctl": ctl}, ensure_ascii=False, separators=(",", ":"))
        assert rx.fullmatch(doc), doc


def test_grammar_compile_time():
    """Budget `grammar_compile` (10-field nested schema, p50 <= 20 ms; gated by bench/perf_gate.py). Uncached."""

    class Inner(BaseModel):
        x: int
        y: str = Field(max_length=10)
        z: list[float] = Field(max_length=4)

    class Ten(BaseModel):
        f1: str = Field(max_length=32)
        f2: int
        f3: float
        f4: bool
        f5: Literal["a", "b", "c"]
        f6: list[str] = Field(max_length=5)
        f7: Inner
        f8: Inner | None = None
        f9: list[Inner] = Field(max_length=3)
        f10: str | None = None

    from epigram.guard import grammar as gm

    schema = Ten.model_json_schema()
    times = []
    for _ in range(50):
        gm._compile_canonical.cache_clear()
        t0 = time.perf_counter()
        compile_schema(schema)
        times.append(time.perf_counter() - t0)
    times.sort()
    p50_ms = times[len(times) // 2] * 1000
    print(f"grammar_compile p50 {p50_ms:.3f} ms")
    assert p50_ms < 20


def test_local_model_passes_grammar():
    from epigram.config import ModelConfig
    from epigram.models.local import LocalModel

    check_opts({"grammar": "root ::= \"x\""})  # accepted by every model; hosted adapters ignore it
    m = LocalModel("local", ModelConfig(provider="local", path="/nonexistent.gguf", price_in_per_mtok=0,
                                        price_out_per_mtok=0))
    g = compile_schema(Address.model_json_schema())
    assert m._sampling({"grammar": g})["grammar"] == g
    assert "grammar" not in m._sampling({})
    assert "grammar" not in m._sampling({"grammar": ""})
