"""Rate limits behind a protocol (seam C3): in-process token buckets in C++."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from epigram import _core
from epigram.config import Config, LimitsConfig
from epigram.errors import HTTPError

log = logging.getLogger("epigram.limits")

MAX_RETRY_AFTER_S = 3600  # RateLimiter reports INT64_MAX when a cost can never be met
# Buckets of keys that stopped sending are dropped once they are full again and idle this long. A full bucket and a
# missing one behave the same (a new bucket starts full), so sweeping changes no limit, it only bounds memory.
SWEEP_INTERVAL_NS = 60 * 1_000_000_000
SWEEP_IDLE_NS = 600 * 1_000_000_000


def retry_after_seconds(retry_after_ns: int) -> int:
    """Whole seconds for `Retry-After`: rounded up, at least 1, at most 3600."""
    if retry_after_ns >= MAX_RETRY_AFTER_S * 1_000_000_000:
        return MAX_RETRY_AFTER_S
    return max(1, min(MAX_RETRY_AFTER_S, math.ceil(retry_after_ns / 1_000_000_000)))


def limits_for(config: Config, profile: str) -> LimitsConfig:
    """The `[limits.<profile>]` table; unknown profiles fall back to `default`."""
    found = config.limits.get(profile)
    if found is None:
        log.warning("limits profile %r is not configured; using 'default'", profile)
        found = config.limits.get("default") or LimitsConfig()
    return found


@runtime_checkable
class Limiter(Protocol):
    async def take_request(self, key_id: str, profile: str) -> None:
        """Debit one request or raise HTTPError 429 `rate_limited` with `Retry-After`."""
        ...

    async def take_tokens(self, key_id: str, profile: str, estimate: int) -> None:
        """Debit the pre-flight token estimate or raise HTTPError 429 `rate_limited` with `Retry-After`."""
        ...

    async def correct_tokens(self, key_id: str, profile: str, estimate: int, actual: int) -> None:
        """Refund (or charge) the difference between the estimate and real usage."""
        ...


class LocalLimiter:
    """Per-key request bucket (capacity rpm, refill rpm/60) and token bucket (capacity tpm, refill tpm/60)."""

    def __init__(self, config: Config, clock: Callable[[], int] = time.monotonic_ns):
        self.config = config
        self._clock = clock
        self._rl = _core.RateLimiter()
        self._next_sweep = self._clock() + SWEEP_INTERVAL_NS

    def _take(self, bucket: str, capacity: float, cost: float, what: str) -> None:
        now = self._clock()
        if now >= self._next_sweep:  # at most once a minute, on the request path: no extra task or thread
            self._next_sweep = now + SWEEP_INTERVAL_NS
            self._rl.sweep(now, SWEEP_IDLE_NS)
        allowed, retry_ns, _ = self._rl.take(bucket, capacity, capacity / 60.0, cost, now)
        if not allowed:
            secs = retry_after_seconds(retry_ns)
            raise HTTPError(
                429, "rate_limited", f"{what} rate limit exceeded; retry in {secs} s", headers={"Retry-After": str(secs)}
            )

    async def take_request(self, key_id: str, profile: str) -> None:
        lim = limits_for(self.config, profile)
        self._take(f"{key_id}:req", float(lim.requests_per_min), 1.0, "request")

    async def take_tokens(self, key_id: str, profile: str, estimate: int) -> None:
        lim = limits_for(self.config, profile)
        self._take(f"{key_id}:tok", float(lim.tokens_per_min), float(max(0, estimate)), "token")

    async def correct_tokens(self, key_id: str, profile: str, estimate: int, actual: int) -> None:
        delta = float(estimate - actual)
        if delta == 0:
            return
        lim = limits_for(self.config, profile)
        cap = float(lim.tokens_per_min)
        self._rl.adjust(f"{key_id}:tok", cap, cap / 60.0, delta, self._clock())
