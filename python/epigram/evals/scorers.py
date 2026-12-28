"""Eval scorers: each scores one output from 0 to 1 against one `expect` entry.

| Scorer | `value` | Score |
|---|---|---|
| `exact` | text | 1 when the output, without leading and trailing whitespace, equals the text |
| `contains` | text | 1 when the output contains the text (case-sensitive) |
| `regex` | pattern | 1 when the pattern matches anywhere in the output (Python `re.search`) |
| `json_schema` | JSON Schema table | 1 when the output is JSON valid for the schema (a subset, below) |
| `similarity` | reference text | cosine similarity of the two embeddings (`similarity_model`), below 0 counted as 0 |
| `llm_judge` | a yes/no question | 1 when `judge_model` answers yes, 0 when it answers no (decision R5: one question per failure type) |

A scorer that cannot score (no embedding, a judge reply that is neither yes nor no) raises `ScoreError`: the case is an
error (score 0, F605), never a silent 0.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol


class ScoreError(Exception):
    """A scorer could not score this output."""


@dataclass(frozen=True, slots=True)
class ScoreContext:
    """What scorers may call: the suite's judge (`question, output -> reply text`) and embedding model."""

    judge: Callable[[str, str], Awaitable[str]] | None = None
    embed: Callable[[list[str]], Awaitable[list[list[float]]]] | None = None


class Scorer(Protocol):
    def check(self, value: Any) -> str | None:
        """Problem with the `value` of an expect entry (reported as F213 when the suite loads), or None."""
        ...

    async def score(self, output: str, expect: dict[str, Any], ctx: ScoreContext) -> float: ...


def _text_value(value: Any) -> str | None:
    return None if isinstance(value, str) and value else "value must be a non-empty string"


class Exact:
    def check(self, value: Any) -> str | None:
        return None if isinstance(value, str) else "value must be a string"

    async def score(self, output: str, expect: dict[str, Any], ctx: ScoreContext) -> float:
        return 1.0 if output.strip() == expect["value"].strip() else 0.0


class Contains:
    def check(self, value: Any) -> str | None:
        return _text_value(value)

    async def score(self, output: str, expect: dict[str, Any], ctx: ScoreContext) -> float:
        return 1.0 if expect["value"] in output else 0.0


class Regex:
    def check(self, value: Any) -> str | None:
        if (problem := _text_value(value)) is not None:
            return problem
        try:
            re.compile(value)
        except re.error as exc:
            return f"invalid pattern: {exc}"
        return None

    async def score(self, output: str, expect: dict[str, Any], ctx: ScoreContext) -> float:
        return 1.0 if re.search(expect["value"], output) else 0.0


class JsonSchema:
    def check(self, value: Any) -> str | None:
        if not isinstance(value, dict):
            return "value must be a JSON Schema table"
        return schema_problem(value)

    async def score(self, output: str, expect: dict[str, Any], ctx: ScoreContext) -> float:
        try:
            data = json.loads(output)
        except (json.JSONDecodeError, RecursionError):
            return 0.0
        return 1.0 if conforms(data, expect["value"]) else 0.0


class Similarity:
    def check(self, value: Any) -> str | None:
        return _text_value(value)

    async def score(self, output: str, expect: dict[str, Any], ctx: ScoreContext) -> float:
        if ctx.embed is None:
            raise ScoreError("similarity needs similarity_model")
        if not output:
            return 0.0
        a, b = await ctx.embed([output, expect["value"]])
        na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
        if not na or not nb or len(a) != len(b):
            raise ScoreError("similarity: the embedding model returned an empty or mismatched vector")
        return min(1.0, max(0.0, sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)))


_YES_NO = re.compile(r"^\W*(yes|no)\b", re.IGNORECASE)


class LlmJudge:
    def check(self, value: Any) -> str | None:
        return _text_value(value)

    async def score(self, output: str, expect: dict[str, Any], ctx: ScoreContext) -> float:
        if ctx.judge is None:
            raise ScoreError("llm_judge needs judge_model")
        reply = await ctx.judge(expect["value"], output)
        m = _YES_NO.match(reply or "")
        if m is None:
            raise ScoreError("llm_judge: the judge answered neither yes nor no")
        return 1.0 if m.group(1).lower() == "yes" else 0.0


JUDGE_INSTRUCTIONS = (
    "You check one answer against one question. Reply with exactly one word: yes or no.\n\n"
    "Question: {question}\n\nAnswer to check:\n{output}"
)

SCORERS: dict[str, Scorer] = {
    "exact": Exact(),
    "contains": Contains(),
    "regex": Regex(),
    "json_schema": JsonSchema(),
    "similarity": Similarity(),
    "llm_judge": LlmJudge(),
}

# ---------------------------------------------------------------------------------------------------- JSON Schema
# The subset the local grammar compiler supports, plus string lengths and numeric ranges. Any other
# keyword is F213 when the suite loads, never silently ignored.
_ANNOTATIONS = frozenset({"title", "description", "default", "examples", "$schema", "$id", "$comment"})
_KEYWORDS = _ANNOTATIONS | frozenset({
    "type", "properties", "required", "additionalProperties", "items", "minItems", "maxItems", "enum", "const",
    "minLength", "maxLength", "minimum", "maximum", "anyOf", "$ref", "$defs", "definitions",
})
_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})


def schema_problem(schema: Any, path: str = "#", depth: int = 0) -> str | None:
    if depth > 32:
        return "schema nested too deeply"
    if isinstance(schema, bool):
        return None
    if not isinstance(schema, dict):
        return f"{path}: a schema must be a table"
    unknown = set(schema) - _KEYWORDS
    if unknown:
        return f"{path}: unsupported JSON Schema keyword(s) {', '.join(sorted(unknown))}"
    t = schema.get("type")
    for name in [t] if isinstance(t, str) else (t or []):
        if name not in _TYPES:
            return f"{path}: unknown type {name!r}"
    ref = schema.get("$ref")
    if ref is not None and not (isinstance(ref, str) and ref.startswith(("#/$defs/", "#/definitions/"))):
        return f"{path}: only local $ref to #/$defs/<name> is supported"
    children: list[tuple[str, Any]] = []
    for key in ("$defs", "definitions", "properties"):
        for k, v in (schema.get(key) or {}).items():
            children.append((f"{path}/{key}/{k}", v))
    if "items" in schema:
        children.append((f"{path}/items", schema["items"]))
    for i, v in enumerate(schema.get("anyOf") or []):
        children.append((f"{path}/anyOf/{i}", v))
    if isinstance(schema.get("additionalProperties"), dict):
        children.append((f"{path}/additionalProperties", schema["additionalProperties"]))
    for p, child in children:
        if (problem := schema_problem(child, p, depth + 1)) is not None:
            return problem
    return None


def _type_ok(value: Any, t: str) -> bool:
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "string":
        return isinstance(value, str)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "null":
        return value is None
    if isinstance(value, bool):
        return False
    if t == "integer":
        return isinstance(value, int) or (isinstance(value, float) and value.is_integer())
    return isinstance(value, (int, float))  # number


def _resolve(root: dict[str, Any], ref: str) -> Any:
    node: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            return False  # an unknown reference matches nothing
        node = node[part]
    return node


def conforms(value: Any, schema: Any, root: dict[str, Any] | None = None, depth: int = 0) -> bool:
    """Whether `value` is valid for `schema` (the subset above)."""
    if isinstance(schema, bool):
        return schema
    root = root if root is not None else schema
    if depth > 64:
        return False
    if "$ref" in schema:
        return conforms(value, _resolve(root, schema["$ref"]), root, depth + 1)  # type: ignore[arg-type]
    if "anyOf" in schema and not any(conforms(value, s, root, depth + 1) for s in schema["anyOf"]):
        return False
    t = schema.get("type")
    if t is not None and not any(_type_ok(value, x) for x in ([t] if isinstance(t, str) else t)):
        return False
    if "const" in schema and value != schema["const"]:
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", math.inf):
            return False
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            return False
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", math.inf):
            return False
        if "items" in schema and not all(conforms(v, schema["items"], root, depth + 1) for v in value):
            return False
    elif isinstance(value, dict):
        props = schema.get("properties") or {}
        if any(k not in value for k in schema.get("required") or []):
            return False
        extra = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                if not conforms(v, props[k], root, depth + 1):
                    return False
            elif extra is False or (isinstance(extra, dict) and not conforms(v, extra, root, depth + 1)):
                return False
    return True
