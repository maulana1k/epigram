"""A request that cannot fit n_ctx is a 422 through the real engine (model-gated)."""

from __future__ import annotations

import asyncio

import pytest
from epigram.config import ModelConfig
from epigram.errors import HTTPError
from epigram.models.local import LocalModel
from epigram.types import Message


def test_prompt_plus_max_tokens_over_n_ctx_is_422(test_model):
    async def main():
        m = LocalModel("local", ModelConfig(provider="local", path=test_model, n_ctx=256, price_in_per_mtok=0,
                                            price_out_per_mtok=0))
        await m.start()
        try:
            with pytest.raises(HTTPError) as info:
                async for _ in m.stream([Message(role="user", content="hi")], max_tokens=1000):
                    pass
            assert info.value.status == 422 and info.value.code == "invalid_request"
            assert "n_ctx" in info.value.message
        finally:
            await m.aclose()

    asyncio.run(main())
