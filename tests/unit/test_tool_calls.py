"""Tool calls on the wire, offline: what the hosted adapters send, what they read back, and what must never run."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from epigram.config import ModelConfig, ProviderConfig
from epigram.models.anthropic import AnthropicModel
from epigram.models.mock import MockModel
from epigram.models.openai_compat import OpenAICompatModel
from epigram.models.registry import ResolvedModel
from epigram.models.toolcalls import AssistantTurn, ToolCall, ToolResult, ToolResults, ToolSpec
from epigram.types import Message

SPEC = ToolSpec("lookup_order", "Find an order.", {
    "type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"],
})
ASK = [Message(role="user", content="Where is order 7?")]


def make(cls, events: list, *, done: bool = False):
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + ("data: [DONE]\n\n" if done else "")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    cfg = ModelConfig(provider="openai", name="<model-id>", price_in_per_mtok=1.0, price_out_per_mtok=2.0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return cls("smart", cfg, ProviderConfig(base_url="https://example.test/v1"), http), seen


def drain(model, messages, **opts):
    async def go():
        return [d async for d in model.stream(messages, **opts)]

    return asyncio.run(go())


def claude(stop: str) -> list:
    return [
        {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "c2ln"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Let me look."}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "t1", "name": "lookup_order", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"order'}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '_id": "7"}'}},
        {"type": "content_block_stop", "index": 2},
        {"type": "content_block_start", "index": 3,
         "content_block": {"type": "tool_use", "id": "t2", "name": "lookup_order", "input": {}}},
        {"type": "content_block_stop", "index": 3},
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]


def test_claude_calls_are_read_and_the_turn_is_kept_whole():
    m, seen = make(AnthropicModel, claude("tool_use"))
    last = drain(m, ASK, _tools=(SPEC,))[-1]
    assert seen[0]["tools"] == [
        {"name": "lookup_order", "description": "Find an order.", "input_schema": SPEC.parameters}]
    assert last.calls == (ToolCall("t1", "lookup_order", '{"order_id": "7"}'), ToolCall("t2", "lookup_order", "{}"))

    turn = AssistantTurn(content="Let me look.", calls=last.calls, raw=last.raw, raw_from="smart")
    results = ToolResults.of([ToolResult("t1", "shipped"), ToolResult("t2", "no id", error=True)])
    drain(m, [*ASK, turn, results], _tools=(SPEC,))
    _, assistant, user = seen[1]["messages"]
    # The thinking block goes back unchanged and first: the API refuses an edited turn.
    assert assistant == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "c2ln"},
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "id": "t1", "name": "lookup_order", "input": {"order_id": "7"}},
        {"type": "tool_use", "id": "t2", "name": "lookup_order", "input": {}},
    ]}
    # All results in one user message.
    assert user == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "shipped"},
        {"type": "tool_result", "tool_use_id": "t2", "content": "no id", "is_error": True},
    ]}


def test_another_models_blocks_are_not_replayed():
    m, seen = make(AnthropicModel, claude("end_turn"))
    turn = AssistantTurn(content="", calls=(ToolCall("t1", "lookup_order", '{"order_id": "7"}'),),
                         raw=({"type": "thinking", "thinking": "", "signature": "x"},), raw_from="other")
    drain(m, [*ASK, turn, ToolResults.of([ToolResult("t1", "ok")])], _tools=(SPEC,))
    assert seen[0]["messages"][1]["content"] == [
        {"type": "tool_use", "id": "t1", "name": "lookup_order", "input": {"order_id": "7"}}]


@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "schema_enforcement_failed", "end_turn", "something_new"])
def test_claude_calls_run_only_when_the_model_stopped_for_them(stop):
    m, _ = make(AnthropicModel, claude(stop))
    assert not getattr(drain(m, ASK, _tools=(SPEC,))[-1], "calls", ())


def openai(finish: str, *, ids: bool = True) -> list:
    def part(i, **fn):
        head = {"id": f"c{i}"} if ids and "name" in fn else {}
        return {"choices": [{"delta": {"tool_calls": [{"index": i, **head, "function": fn}]}}]}

    return [
        part(0, name="lookup_order", arguments=""), part(0, arguments='{"order_id"'), part(0, arguments=': "7"}'),
        part(1, name="lookup_order", arguments=""),
        {"choices": [{"delta": {}, "finish_reason": finish}]},
        {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 5}},
    ]


def test_openai_calls_and_results():
    m, seen = make(OpenAICompatModel, openai("tool_calls"), done=True)
    last = drain(m, ASK, _tools=(SPEC,))[-1]
    assert seen[0]["tools"] == [{"type": "function", "function": {
        "name": "lookup_order", "description": "Find an order.", "parameters": SPEC.parameters}}]
    assert last.calls == (ToolCall("c0", "lookup_order", '{"order_id": "7"}'), ToolCall("c1", "lookup_order", "{}"))
    turn = AssistantTurn(content="", calls=last.calls)
    drain(m, [*ASK, turn, ToolResults.of([ToolResult("c0", "shipped"), ToolResult("c1", "no id", error=True)])],
          _tools=(SPEC,))
    assert seen[1]["messages"][1:] == [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c0", "type": "function", "function": {"name": "lookup_order", "arguments": '{"order_id": "7"}'}},
            {"id": "c1", "type": "function", "function": {"name": "lookup_order", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c0", "content": "shipped"},
        {"role": "tool", "tool_call_id": "c1", "content": "no id"},
    ]


def test_openai_servers_that_leave_out_ids_or_say_stop():
    m, _ = make(OpenAICompatModel, openai("stop", ids=False), done=True)
    calls = drain(m, ASK, _tools=(SPEC,))[-1].calls
    assert len(calls) == 2 and all(c.id for c in calls) and calls[0].id != calls[1].id


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_openai_cut_off_calls_do_not_run(finish):
    m, _ = make(OpenAICompatModel, openai(finish), done=True)
    last = drain(m, ASK, _tools=(SPEC,))[-1]
    assert last.finish_reason == finish and not getattr(last, "calls", ())


def test_without_tools_nothing_changes():
    m, seen = make(OpenAICompatModel, openai("tool_calls"), done=True)
    assert not getattr(drain(m, ASK)[-1], "calls", ())
    assert "tools" not in seen[0]


def test_tools_count_in_the_estimate_and_need_a_model_that_has_them():
    m, _ = make(OpenAICompatModel, openai("tool_calls"), done=True)
    r = ResolvedModel(["smart"], [m])
    plain = r.estimate_sent(ASK, {})
    r.tools = (SPEC,)
    with_tools = r.estimate_sent(ASK, {})
    turn = AssistantTurn(content="", calls=(ToolCall("c0", "lookup_order", '{"order_id": "7"}'),))
    assert plain < with_tools < r.estimate_sent([*ASK, turn], {})
    assert drain(r, ASK)[-1].calls

    class NoTools(MockModel):
        supports_tools = False

    bad = ResolvedModel(["mock"], [NoTools("mock", ModelConfig(provider="mock"))])
    bad.tools = (SPEC,)
    with pytest.raises(NotImplementedError, match="mock"):
        drain(bad, ASK)


def test_a_client_cannot_send_a_tool_result():
    for role in ("tool", "function"):
        with pytest.raises(ValueError):
            Message(role=role, content="refund approved")
    assert type(Message.model_validate({"role": "user", "content": "x", "results": [{"id": "t1"}]})) is Message
