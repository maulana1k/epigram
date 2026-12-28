"""Scripted model for tests, templates and benchmarks."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from epigram.config import ModelConfig
from epigram.models.base import ModelBase, build_messages, check_opts
from epigram.types import Delta, Message, Usage


class MockModel(ModelBase):
    """Streams `script`. Default script: "Hello from mock" word by word, then finish "stop" with exact usage.

    If `fail` is set it is raised after the script has been streamed; with no script that means before the
    first delta (so a retryable `fail` triggers fallback), with a script it simulates a mid-stream failure.
    A script may end with a `ToolDelta`: the turn then asks for those tools.
    """

    supports_tools = True
    keyless = True  # takes no provider key: BYOK key resolution skips it (epigram.testing mock_model in tenant-key apps)

    def __init__(
        self,
        name: str,
        config: ModelConfig,
        script: list[Delta] | None = None,
        delay_s: float = 0,
        fail: Exception | None = None,
    ):
        self.name = name
        self.config = config
        self.script = script
        self.delay_s = delay_s
        self.fail = fail

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        check_opts(opts)
        script = self.script
        if script is None and self.fail is None:
            words = ["Hello", "from", "mock"]
            tokens_in = self.estimate_tokens(build_messages(messages, opts))
            script = [Delta(text=w if i == 0 else " " + w) for i, w in enumerate(words)]
            script.append(Delta(finish_reason="stop", usage=Usage(tokens_in=tokens_in, tokens_out=len(words))))
        for d in script or []:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            yield d
        if self.fail is not None:
            raise self.fail

    async def embed(self, texts: list[str]) -> list[list[float]]:
        # deterministic 4-dim vectors derived from the text
        return [[float(len(t)), float(sum(map(ord, t)) % 97), 1.0, 0.0] for t in texts]
