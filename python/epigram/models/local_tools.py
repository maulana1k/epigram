"""Tool calls on local GGUF models. Internal.

The engine's chat template takes only (role, content) pairs, so the tools go into the system prompt, and a grammar
holds each turn to one of two forms:

- tool calls: the output starts with `CALL`, one block per call;
- a plain answer: anything else. It cannot start with white space, so its first characters already tell it from a call
  and it streams at once; and it cannot contain a tag of the protocol, so none reaches the user.

The tags are those of the Hermes and Qwen models. Text in messages cannot pass for a call or a result: `_plain`
breaks up every tag in it before the model reads it.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from epigram.guard.grammar import (
    _ALL_TYPE_KEYWORDS,
    _ANNOTATIONS,
    _DEFS,
    _PRIMITIVES,
    UnsupportedSchema,
    _Compiler,
    _lit,
)
from epigram.models.toolcalls import (
    AssistantTurn,
    ToolCall,
    ToolResult,
    ToolResults,
    ToolSpec,
    arguments_object,
    specs_text,
)
from epigram.types import Message

CALL = "<tool_call>\n"
CALL_END = "\n</tool_call>"
GRAMMAR_ROOT = "tools-root"
MAX_CALLS = 8  # in one turn: a small model that repeats itself would otherwise write calls until max_tokens
_MAX_ITEMS = 100  # llama.cpp refuses a grammar with large repetitions: longer bounds are left to the validation

_TAGS = ("<tool_call", "</tool_call", "<tool_response", "</tool_response")
_TAG_START = re.compile(r"<(?=[^\w<>]{0,8}tool_(?:call|response))", re.IGNORECASE)
_NAME = re.compile(r'\{"name": "([a-zA-Z0-9_-]{1,64})", "arguments": ')
_GBNF_WORD = re.compile(r'"(?:\\.|[^"\\])*"|\[(?:\\.|[^\]\\])*\]|([a-zA-Z][a-zA-Z0-9-]*)')
_JSON = json.JSONDecoder()

_SYSTEM = """# Tools

You may call one or more functions to assist with the user query.

You are provided with function signatures within <tools></tools> XML tags:
<tools>
{tools}
</tools>

For each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:
<tool_call>
{{"name": <function-name>, "arguments": <args-json-object>}}
</tool_call>

If no function is needed, answer the user directly."""


# ------------------------------------------------------------------ what the model reads


def _plain(text: str) -> str:
    """`text` without anything the model could read as a tag of the protocol."""
    return _TAG_START.sub("&lt;", text)


def _in_json(text: str) -> str:
    """The same for JSON text, where `<` only occurs in strings and the escape keeps the value."""
    return _TAG_START.sub(r"\\u003c", text)


def _call_text(call: ToolCall) -> str:
    # The model's own text when it is an object, so that the next step repeats what this model wrote.
    arguments = call.arguments.strip() if arguments_object(call) else "{}"
    return f'{CALL}{{"name": {_in_json(json.dumps(call.name))}, "arguments": {_in_json(arguments)}}}{CALL_END}'


def _result_text(result: ToolResult) -> str:
    return f"<tool_response>\n{'Error: ' if result.error else ''}{_plain(result.content)}\n</tool_response>"


def prompt(messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> list[tuple[str, str]]:
    """The (role, content) pairs of a call. Each message is written without looking at later ones, so the prompt of a
    step starts with the prompt of the step before it and the prefix cache can reuse it."""
    if not tools and not any(isinstance(m, AssistantTurn | ToolResults) for m in messages):
        return [(m.role, m.content) for m in messages]
    out: list[tuple[str, str]] = []
    order: dict[str, int] = {}  # of the calls of the latest turn: results are told apart by their order only
    for m in messages:
        if isinstance(m, AssistantTurn):
            order = {c.id: i for i, c in enumerate(m.calls)}
            text = "\n".join([*([_plain(m.content)] if m.content else []), *map(_call_text, m.calls)])
        elif isinstance(m, ToolResults):
            text = "\n".join(map(_result_text, sorted(m.results, key=lambda r: order.get(r.id, len(order)))))
        else:
            text = _plain(m.content)
        out.append((m.role, text))
    if tools:
        described = _compiled(specs_text(tools))[0]
        if out and out[0][0] == "system":
            out[0] = ("system", f"{out[0][1]}\n\n{described}")
        else:
            out.insert(0, ("system", described))
    return out


# ------------------------------------------------------------------ what the model may write


class _Arguments(_Compiler):
    """The grammar of a tool's arguments. Where the schema uses something a grammar cannot hold (a pattern, a range, a
    recursive type), only that part is relaxed, to its type or to any JSON value: the grammar then never rules out valid
    arguments, and the agent loop validates them all before a tool runs."""

    def __init__(self, root: dict[str, Any], shared: _Compiler | None):
        super().__init__(root)
        if shared is not None:
            self.rules, self.bodies, self.used_primitives = shared.rules, shared.bodies, shared.used_primitives

    def arguments(self) -> str:
        self.ref_stack.append("#")
        return self.visit(self.root, "#") if self.root.get("type") == "object" else self.any("object")

    def visit(self, schema: Any, ptr: str) -> str:
        try:
            return super().visit(schema, ptr)
        except UnsupportedSchema:
            pass
        if not isinstance(schema, dict) or "type" not in schema:
            return self.any("value")
        known = {k: v for k, v in schema.items() if k in _ANNOTATIONS | _DEFS | _ALL_TYPE_KEYWORDS | {"type"}}
        if known != schema:
            return self.visit(known, ptr)
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        return " | ".join(dict.fromkeys(self.any(t) for t in types)) or self.any("value")

    def array(self, schema: dict[str, Any], ptr: str) -> str:
        bounds = [k for k in ("minItems", "maxItems") if isinstance(schema.get(k), int) and schema[k] > _MAX_ITEMS]
        return super().array({k: v for k, v in schema.items() if k not in bounds}, ptr)

    def any(self, what: Any) -> str:
        """Any JSON of a type, or any `value`."""
        if what == "null":
            return '"null"'
        if what in ("string", "integer", "number", "boolean"):
            return self.primitive(what)
        for name in ("string", "number", "boolean"):
            self.primitive(name)
        self.rules["json-value"] = 'json-object | json-array | string | number | boolean | "null"'
        self.rules["json-object"] = '"{" (string ":" json-value ("," string ":" json-value)*)? "}"'
        self.rules["json-array"] = '"[" (json-value ("," json-value)*)? "]"'
        return f"json-{what}" if what in ("object", "array") else "json-value"


def _answer_rules() -> list[str]:
    """Rules for text without any of `_TAGS`: one rule per part of a tag that was just written."""
    parts = sorted({t[:n] for t in _TAGS for n in range(len(t))}, key=lambda p: (len(p), p))
    name = {p: f"tools-text-{i}" for i, p in enumerate(parts)}
    rules = [f'tools-answer ::= "" | "<" {name["<"]} | [^< \\t\\r\\n] {name[""]}']
    for p in parts:
        following = sorted({t[len(p)] for t in _TAGS if t.startswith(p)})
        alts = [f'"{c}" {name[p + c]}' for c in following if p + c in name]
        if "<" not in following:
            alts.append(f'"<" {name["<"]}')
        others = "".join(c for c in following if c != "<")
        rules.append(f'{name[p]} ::= "" | {" | ".join(alts)} | [^<{others}] {name[""]}')
    return rules


@lru_cache(maxsize=256)
def _compiled(specs: str) -> tuple[str, str]:
    """The tools as the system prompt describes them, and the rules of `tools-calls`, from `specs_text(tools)`."""
    lines, bodies = [], []
    compiler: _Arguments | None = None
    for name, description, parameters in json.loads(specs):
        lines.append(_in_json(json.dumps(
            {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}},
            ensure_ascii=False)))
        compiler = _Arguments(parameters, compiler)
        head = f'{{"name": {json.dumps(name)}, "arguments": '
        bodies.append(f'{_lit(head)} ({compiler.arguments()}) "}}"')
    assert compiler is not None
    rules = [
        f'calls ::= call ("\\n" call){{0,{MAX_CALLS - 1}}}',
        f"call ::= {_lit(CALL)} ({' | '.join(bodies)}) {_lit(CALL_END)}",
        *(f"{n} ::= {_PRIMITIVES[n]}" for n in _PRIMITIVES if n in compiler.used_primitives),
        *(f"{n} ::= {body}" for n, body in compiler.rules.items()),
    ]
    # Every rule gets a prefix, so that the grammar can stand next to the one of a schema route.
    text = _GBNF_WORD.sub(lambda m: f"tools-{m[1]}" if m[1] else m[0], "\n".join(rules))
    return _SYSTEM.format(tools="\n".join(lines)), text


def turn_grammar(tools: Sequence[ToolSpec], answer: str | None = None) -> str:
    """GBNF for one turn, with the root rule `GRAMMAR_ROOT`. `answer`: a grammar (root rule `root`) that the plain
    answer must match, as on a schema route."""
    calls = _compiled(specs_text(tools))[1]
    if answer:
        return "\n".join([f"{GRAMMAR_ROOT} ::= tools-calls | root", calls, answer])
    return "\n".join([f"{GRAMMAR_ROOT} ::= tools-calls | tools-answer", calls, *_answer_rules()]) + "\n"


# ------------------------------------------------------------------ what the model wrote


class TurnReader:
    """Tells the calls of a turn from its text while it streams."""

    __slots__ = ("_answering", "_held")

    def __init__(self) -> None:
        self._held = ""
        self._answering = False

    def feed(self, text: str) -> str:
        """The part of the output that is known to be an answer."""
        if self._answering:
            return text
        self._held += text
        if self._held.startswith(CALL) or CALL.startswith(self._held):
            return ""
        self._answering = True
        return self._held

    def end(self) -> tuple[str, tuple[ToolCall, ...]]:
        """The rest of the answer, or the calls, of a turn that the model ended itself. ValueError: the turn stops
        inside a call."""
        if self._answering or not self._held.startswith(CALL):
            return ("" if self._answering else self._held), ()
        return "", _parse(self._held)


def _parse(text: str) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    at = 0
    while True:
        head = _NAME.match(text, at + len(CALL)) if text.startswith(CALL, at) else None
        if head is None:
            raise ValueError("not a tool call")
        try:
            _, end = _JSON.raw_decode(text, head.end())
        except RecursionError:
            raise ValueError("arguments are nested too deeply") from None
        if not text.startswith("}" + CALL_END, end):
            raise ValueError("unfinished tool call")
        # Random, not counted: ids must differ between the turns of a run, which this model does not know about.
        calls.append(ToolCall(f"call_{uuid.uuid4().hex}", head[1], text[head.end():end]))
        at = end + 1 + len(CALL_END)
        if at == len(text):
            return tuple(calls)
        if text[at] != "\n":
            raise ValueError("text after a tool call")
        at += 1
