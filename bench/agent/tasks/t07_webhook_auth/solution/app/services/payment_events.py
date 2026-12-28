from collections import Counter

from epigram import service


@service
class PaymentEvents:
    """Counts webhook events per event type, in memory."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def record(self, event: str) -> None:
        self.counts[event] += 1
