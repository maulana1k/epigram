"""Engine `Invalid` errors caused by the request map to HTTP 422; `Full` stays a retryable upstream error."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from epigram.config import ModelConfig
from epigram.errors import CoreError, HTTPError, UpstreamError
from epigram.models.local import LocalModel
from epigram.types import Message


def core_error(code: str, message: str) -> CoreError:
    exc = CoreError(message)
    exc.code = code
    return exc


def model_with_submit_error(exc: CoreError) -> LocalModel:
    m = LocalModel("local", ModelConfig(provider="local", path="/nonexistent.gguf", price_in_per_mtok=0, price_out_per_mtok=0))

    def open_chat(msgs, **sampling):
        raise exc

    m._handle = SimpleNamespace(closed=False, open_chat=open_chat, release=lambda ls: None)
    return m


def run_stream(m: LocalModel) -> None:
    async def main():
        async for _ in m.stream([Message(role="user", content="hi")], max_tokens=10):
            pass

    asyncio.run(main())


def test_invalid_request_maps_to_422():
    msg = "prompt tokens (30) + max_tokens (4096) exceed n_ctx (2048)"
    with pytest.raises(HTTPError) as info:
        run_stream(model_with_submit_error(core_error("Invalid", msg)))
    assert info.value.status == 422 and info.value.code == "invalid_request"
    assert "n_ctx (2048)" in info.value.message and "'local'" in info.value.message


def test_full_stays_retryable_upstream_error():
    with pytest.raises(UpstreamError) as info:
        run_stream(model_with_submit_error(core_error("Full", "engine queue is full")))
    assert info.value.retryable is True
