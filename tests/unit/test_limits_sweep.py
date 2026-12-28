"""LocalLimiter drops the buckets of keys that stopped sending (RateLimiter.sweep must be called)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from epigram.config import Config, LimitsConfig
from epigram.errors import HTTPError
from epigram.runtime.limits import SWEEP_IDLE_NS, SWEEP_INTERVAL_NS, LocalLimiter


def test_idle_full_buckets_are_swept_and_limits_unchanged() -> None:
    now = [0]
    config = Config(limits={"default": LimitsConfig(requests_per_min=60)}, root=Path("."))
    lim = LocalLimiter(config, clock=lambda: now[0])

    async def run() -> None:
        for i in range(50):
            await lim.take_request(f"key-{i}", "default")
        assert lim._rl.size() == 50
        now[0] += SWEEP_INTERVAL_NS - 1
        await lim.take_request("key-0", "default")
        assert lim._rl.size() == 50  # not yet: at most one sweep a minute
        now[0] += SWEEP_IDLE_NS + 1  # every bucket refilled and idle long enough
        await lim.take_request("key-new", "default")
        assert lim._rl.size() == 1  # only the bucket just used is left
        # A swept key starts again with a full bucket, as it would have had anyway: 60 requests pass, the 61st not.
        for _ in range(60):
            await lim.take_request("key-1", "default")
        with pytest.raises(HTTPError) as exc:
            await lim.take_request("key-1", "default")
        assert exc.value.status == 429 and exc.value.code == "rate_limited"

    asyncio.run(run())
