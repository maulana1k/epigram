"""Anthropic Messages adapter.

Schema routes on a provider with ``structured_output = true`` send ``output_config.format`` (``json_schema``) from
`epigram.guard.schema.provider_format` (Messages API structured outputs, no beta header)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from epigram.config import ModelConfig, ProviderConfig
from epigram.errors import UpstreamError
from epigram.models._http import api_key, iter_sse, open_stream
from epigram.models.base import ModelBase, build_messages, check_opts
from epigram.models.toolcalls import AssistantTurn, ToolCall, ToolDelta, ToolResults, arguments_object
from epigram.types import Delta, Message, Usage

DEFAULT_BASE_URL = "https://api.anthropic.com"
API_VERSION = "2023-06-01"
# `schema_enforcement_failed` (structured outputs could not match the schema) ends as "stop" with text that fails
# validation, so the route's `on_fail` handles it like any invalid answer.
_STOP = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length"}
_RETRYABLE_ERRORS = {"overloaded_error", "api_error", "rate_limit_error"}


def _wire(m: Message, model: str) -> dict[str, Any]:
    if isinstance(m, AssistantTurn):
        if m.raw is not None and m.raw_from == model:
            return {"role": "assistant", "content": list(m.raw)}
        text = [{"type": "text", "text": m.content}] if m.content else []
        calls = [{"type": "tool_use", "id": c.id, "name": c.name, "input": arguments_object(c)} for c in m.calls]
        return {"role": "assistant", "content": [*text, *calls]}
    if isinstance(m, ToolResults):
        return {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r.id, "content": r.content, **({"is_error": True} if r.error else {})}
            for r in m.results
        ]}
    return m.model_dump()


class _Blocks:
    """The content blocks of a turn, put together from its events."""

    def __init__(self) -> None:
        self.blocks: dict[int, dict[str, Any]] = {}
        self.json: dict[int, list[str]] = {}

    def feed(self, kind: str, payload: dict[str, Any]) -> None:
        i = payload.get("index", 0)
        if kind == "content_block_start":
            self.blocks[i] = dict(payload.get("content_block") or {})
        elif kind == "content_block_delta" and i in self.blocks:
            delta, block = payload.get("delta") or {}, self.blocks[i]
            what = delta.get("type")
            if what == "input_json_delta":
                self.json.setdefault(i, []).append(delta.get("partial_json") or "")
            elif what in ("text_delta", "thinking_delta", "signature_delta"):
                field = what.removesuffix("_delta")
                block[field] = (block.get(field) or "") + (delta.get(field) or "")

    def turn(self) -> tuple[tuple[ToolCall, ...], tuple[dict[str, Any], ...]]:
        calls = []
        for i, block in sorted(self.blocks.items()):
            if block.get("type") == "tool_use":
                text = "".join(self.json.get(i, ())) or json.dumps(block.get("input") or {})
                call = ToolCall(block["id"], block["name"], text)
                block["input"] = arguments_object(call)
                calls.append(call)
        return tuple(calls), tuple(b for _, b in sorted(self.blocks.items()))


class AnthropicModel(ModelBase):
    supports_tools = True

    def __init__(self, name: str, config: ModelConfig, provider: ProviderConfig, http: httpx.AsyncClient):
        self.name = name
        self.config = config
        self.provider = provider
        self.http = http

    def _headers(self) -> dict[str, str]:
        headers = {"anthropic-version": API_VERSION, "content-type": "application/json"}
        key = api_key(self.provider)
        if key:
            headers["x-api-key"] = key
        return headers

    def _body(self, messages: list[Message], opts: dict[str, Any]) -> dict[str, Any]:
        all_msgs = build_messages(messages, opts)
        system = "\n".join(m.content for m in all_msgs if m.role == "system")
        body: dict[str, Any] = {
            "model": self.config.name,
            "max_tokens": opts.get("max_tokens") or self.config.max_tokens,
            "messages": [_wire(m, self.name) for m in all_msgs if m.role != "system"],
        }
        if system:
            body["system"] = system
        if opts.get("temperature") is not None:
            body["temperature"] = opts["temperature"]
        if opts.get("stop"):
            stop = opts["stop"]
            body["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)  # as the local engine does
        fmt = opts.get("_format")
        if fmt and "output_config" in fmt:  # schema route, provider flag on (epigram.guard.schema.provider_format)
            body["output_config"] = fmt["output_config"]
        if opts.get("_tools"):
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.parameters} for t in opts["_tools"]
            ]
        body["stream"] = True
        return body

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        check_opts(opts)
        url = f"{(self.provider.base_url or DEFAULT_BASE_URL).rstrip('/')}/v1/messages"
        tokens_in = 0
        tokens_cached = 0
        tokens_written = 0
        tokens_out = 0
        finish = "stop"
        started = False
        stopped = False
        reason = None
        blocks = _Blocks() if opts.get("_tools") else None
        async with open_stream(
            self.http, url, json=self._body(messages, opts), headers=self._headers(), timeout=self.provider.timeout_s
        ) as resp:
            try:
                async for event, data in iter_sse(resp):
                    payload = json.loads(data)
                    kind = payload.get("type", event)
                    if blocks is not None:
                        blocks.feed(kind, payload)
                    if kind == "message_start":
                        usage = (payload.get("message") or {}).get("usage") or {}
                        tokens_in = usage.get("input_tokens", 0) or 0
                        tokens_cached = usage.get("cache_read_input_tokens", 0) or 0
                        tokens_written = usage.get("cache_creation_input_tokens", 0) or 0
                    elif kind == "content_block_delta":
                        delta = payload.get("delta") or {}
                        if delta.get("type") == "text_delta" and delta.get("text"):
                            started = True
                            yield Delta(text=delta["text"])
                    elif kind == "message_delta":
                        reason = (payload.get("delta") or {}).get("stop_reason") or reason
                        if reason:
                            finish = _STOP.get(reason, "stop")
                        u = payload.get("usage") or {}
                        tokens_out = u.get("output_tokens", tokens_out)
                        # Input counts here, when present, are cumulative and replace those of message_start.
                        tokens_in = u.get("input_tokens", tokens_in) or tokens_in
                        tokens_cached = u.get("cache_read_input_tokens", tokens_cached) or tokens_cached
                        tokens_written = u.get("cache_creation_input_tokens", tokens_written) or tokens_written
                    elif kind == "message_stop":
                        stopped = True
                        break
                    elif kind == "error":
                        err = payload.get("error") or {}
                        raise UpstreamError(
                            f"anthropic error {err.get('type', 'unknown')}: {err.get('message', '')}",
                            retryable=err.get("type") in _RETRYABLE_ERRORS,
                            before_first_token=not started,
                        )
            except httpx.HTTPError as exc:
                raise UpstreamError(
                    f"upstream stream failed: {type(exc).__name__}: {exc}",
                    retryable=True,
                    before_first_token=not started,
                ) from exc
            except json.JSONDecodeError as exc:
                raise UpstreamError(
                    f"upstream sent invalid JSON in stream: {exc}", retryable=False, before_first_token=not started
                ) from exc
        if not stopped:
            raise UpstreamError("upstream stream ended early", retryable=True, before_first_token=not started)
        # Anthropic counts cache reads and cache writes apart from input_tokens; epigram's tokens_in includes both
        # (the OpenAI meaning, decision R5), so cost_usd prices each part once.
        usage = Usage(
            tokens_in=tokens_in + tokens_cached + tokens_written,
            tokens_out=tokens_out,
            tokens_cached=tokens_cached,
            tokens_cache_write=tokens_written,
        )
        if blocks is not None and reason == "tool_use":  # any other reason: the calls may be cut off or refused
            calls, raw = blocks.turn()
            yield ToolDelta(finish_reason="stop", usage=usage, calls=calls, raw=raw)
            return
        yield Delta(finish_reason=finish, usage=usage)  # type: ignore[arg-type]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError("anthropic has no embeddings API")
