"""OpenAI-compatible chat adapter.

Schema routes on a provider with ``structured_output = true`` send ``response_format`` (``json_schema``, strict when
the schema allows it) from `epigram.guard.schema.provider_format`."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from epigram.config import ModelConfig, ProviderConfig
from epigram.errors import UpstreamError
from epigram.models._http import api_key, error_from_response, iter_sse, open_stream
from epigram.models.base import ModelBase, build_messages, check_opts, estimate_text
from epigram.models.toolcalls import AssistantTurn, ToolCall, ToolDelta, ToolResults
from epigram.types import Delta, Message, Usage

_FINISH = {"stop": "stop", "length": "length", "content_filter": "content_filter"}


def _wire(m: Message) -> list[dict[str, Any]]:
    if isinstance(m, AssistantTurn):
        return [{"role": "assistant", "content": m.content or None, "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}} for c in m.calls
        ]}]
    if isinstance(m, ToolResults):  # the API has no error flag: the text says what went wrong
        return [{"role": "tool", "tool_call_id": r.id, "content": r.content} for r in m.results]
    return [m.model_dump()]


class _Calls:
    """Tool calls put together from the chunks of a turn. Some servers leave out `index` or `id`."""

    def __init__(self) -> None:
        self.parts: dict[int, dict[str, str]] = {}

    def feed(self, chunks: list[dict[str, Any]]) -> None:
        for c in chunks:
            i = c.get("index")
            if i is None:
                i = len(self.parts) if c.get("id") or not self.parts else max(self.parts)
            part = self.parts.setdefault(i, {"id": "", "name": "", "arguments": ""})
            fn = c.get("function") or {}
            part["id"] = part["id"] or c.get("id") or ""
            part["name"] = part["name"] or fn.get("name") or ""
            part["arguments"] += fn.get("arguments") or ""

    def turn(self) -> tuple[ToolCall, ...]:
        return tuple(
            ToolCall(p["id"] or f"call_{uuid.uuid4().hex}", p["name"], p["arguments"] or "{}")
            for _, p in sorted(self.parts.items())
        )


class OpenAICompatModel(ModelBase):
    supports_tools = True

    def __init__(self, name: str, config: ModelConfig, provider: ProviderConfig, http: httpx.AsyncClient):
        self.name = name
        self.config = config
        self.provider = provider
        self.http = http

    @property
    def _base(self) -> str:
        return (self.provider.base_url or "").rstrip("/")

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        key = api_key(self.provider)
        if key:
            headers["authorization"] = f"Bearer {key}"
        return headers

    def _body(self, messages: list[Message], opts: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.config.name,
            "messages": [w for m in build_messages(messages, opts) for w in _wire(m)],
            "max_tokens": opts.get("max_tokens") or self.config.max_tokens,
        }
        if opts.get("temperature") is not None:
            body["temperature"] = opts["temperature"]
        if opts.get("stop"):
            stop = opts["stop"]
            body["stop"] = [stop] if isinstance(stop, str) else list(stop)  # as the local engine does
        fmt = opts.get("_format")
        if fmt and "response_format" in fmt:  # schema route, provider flag on (epigram.guard.schema.provider_format)
            body["response_format"] = fmt["response_format"]
        if opts.get("_tools"):
            body["tools"] = [
                {"type": "function",
                 "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
                for t in opts["_tools"]
            ]
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
        return body

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        check_opts(opts)
        body = self._body(messages, opts)
        text_parts: list[str] = []
        finish: str | None = None
        usage: Usage | None = None
        started = False
        done = False
        calls = _Calls() if opts.get("_tools") else None
        async with open_stream(
            self.http,
            f"{self._base}/chat/completions",
            json=body,
            headers=self._headers(),
            timeout=self.provider.timeout_s,
        ) as resp:
            try:
                async for _event, data in iter_sse(resp):
                    if data.strip() == "[DONE]":
                        done = True
                        break
                    chunk = json.loads(data)
                    if "error" in chunk and not chunk.get("choices"):
                        raise UpstreamError(
                            f"upstream error: {chunk['error']}", retryable=False, before_first_token=not started
                        )
                    choices = chunk.get("choices") or []
                    if choices:
                        choice = choices[0]
                        delta = choice.get("delta") or {}
                        if calls is not None and delta.get("tool_calls"):
                            calls.feed(delta["tool_calls"])
                        text = delta.get("content")
                        if text:
                            started = True
                            text_parts.append(text)
                            yield Delta(text=text)
                        fr = choice.get("finish_reason")
                        if fr:
                            finish = _FINISH.get(fr, "stop")
                    u = chunk.get("usage")
                    if u:  # prompt_tokens already includes the cached tokens (epigram's meaning of tokens_in)
                        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
                        usage = Usage(
                            tokens_in=u.get("prompt_tokens", 0),
                            tokens_out=u.get("completion_tokens", 0),
                            tokens_cached=cached,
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
        if not done and finish is None:
            raise UpstreamError("upstream stream ended early", retryable=True, before_first_token=not started)
        if usage is None:
            usage = Usage(
                tokens_in=self.estimate_tokens(build_messages(messages, opts)),
                tokens_out=max(1, estimate_text("".join(text_parts), self.config)) if text_parts else 0,
                estimated=True,
            )
        if calls is not None and calls.parts and finish == "stop":  # not when the turn was cut off or filtered
            yield ToolDelta(finish_reason="stop", usage=usage, calls=calls.turn())
            return
        yield Delta(finish_reason=finish or "stop", usage=usage)  # type: ignore[arg-type]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            resp = await self.http.post(
                f"{self._base}/embeddings",
                json={"model": self.config.name, "input": texts},
                headers=self._headers(),
                timeout=self.provider.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"upstream request failed: {type(exc).__name__}: {exc}", retryable=True) from exc
        if resp.status_code >= 400:
            raise await error_from_response(resp)
        data = sorted(resp.json()["data"], key=lambda d: d.get("index", 0))
        return [d["embedding"] for d in data]
