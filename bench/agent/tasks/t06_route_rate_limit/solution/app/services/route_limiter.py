import math
import time
from collections import deque

from epigram import HTTPError, service


@service
class SummarizeLimiter:
    """Sliding one-minute window per API key for POST /summarize (in process, like epigram's own limits)."""

    limit = 5
    window_s = 60.0

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}

    def take(self, key_id: str) -> None:
        now = time.monotonic()
        hits = self._hits.setdefault(key_id, deque())
        while hits and now - hits[0] >= self.window_s:
            hits.popleft()
        if len(hits) >= self.limit:
            retry = max(1, math.ceil(self.window_s - (now - hits[0])))
            raise HTTPError(429, "rate_limited", "Too many requests to /summarize",
                            headers={"Retry-After": str(retry)})
        hits.append(now)
