import re

from epigram import service

FAQ = [
    "Refunds: you can request a refund within 30 days of purchase from the Billing page.",
    "Password reset: choose 'Forgot password' on the sign-in page and follow the email link.",
    "Invoices: invoices are emailed monthly and can be downloaded from the Billing page.",
    "Cancel a subscription: open Settings, then Plan, then Cancel. Access lasts until the period ends.",
    "Support hours: the support team answers Monday to Friday, 09:00 to 17:00.",
]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}


@service
class KnowledgeBase:
    """An in-memory list of FAQ strings with naive keyword search."""

    def __init__(self) -> None:
        self.entries = list(FAQ)

    async def search(self, query: str, limit: int = 2) -> list[str]:
        """The `limit` entries sharing the most words with `query` (entries with no shared word are left out)."""
        wanted = _words(query)
        scored = [(len(wanted & _words(entry)), entry) for entry in self.entries]
        scored = [item for item in scored if item[0] > 0]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [entry for _, entry in scored[:limit]]
