"""Tool calls between the agent loop and the model adapters. Internal: none of these names is public API.

The turns are subclasses of `Message` that a request body can never produce, because `Chat` parses plain messages
only: a client cannot send a made-up tool result."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from epigram.types import Delta, Message


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """What the model is told about a tool. `parameters` is the JSON Schema of its arguments."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """What the model asked for. `arguments` is its JSON text, not checked against the schema."""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class ToolResult:
    id: str  # of the ToolCall
    content: str
    error: bool = False


@dataclass(frozen=True, slots=True)
class ToolDelta(Delta):
    """The last delta of a turn that ends in tool calls. An adapter sends it only when the model stopped for the calls:
    calls of a turn that was cut off or refused may be incomplete and must not run."""

    calls: tuple[ToolCall, ...] = ()
    raw: tuple[dict[str, Any], ...] | None = None  # the turn as the provider wrote it


class AssistantTurn(Message):
    """The model's turn that asked for tools. `raw` goes back unchanged to the model that wrote it (`raw_from`), as
    thinking blocks are only valid there and unedited; any other model gets the text and the calls."""

    role: Literal["assistant"] = "assistant"
    calls: tuple[ToolCall, ...]
    raw: tuple[dict[str, Any], ...] | None = None
    raw_from: str | None = None


class ToolResults(Message):
    """The results of all calls of one turn, in one message."""

    role: Literal["user"] = "user"
    results: tuple[ToolResult, ...]

    @classmethod
    def of(cls, results: Sequence[ToolResult]) -> ToolResults:
        return cls(content="\n".join(r.content for r in results), results=tuple(results))


def arguments_object(call: ToolCall) -> dict[str, Any]:
    """The arguments as an object; empty when the model wrote something else."""
    try:
        value = json.loads(call.arguments)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def text_of(m: Message) -> str:
    """The text a token estimate counts for a message."""
    if isinstance(m, AssistantTurn):
        if m.raw is not None:
            return json.dumps(m.raw, ensure_ascii=False)
        return "\n".join([m.content, *(f"{c.name} {c.arguments}" for c in m.calls)])
    return m.content


def specs_text(tools: Sequence[ToolSpec]) -> str:
    return json.dumps([[t.name, t.description, t.parameters] for t in tools], ensure_ascii=False)
