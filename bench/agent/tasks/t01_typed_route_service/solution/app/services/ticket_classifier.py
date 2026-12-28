import re

from epigram import service

BILLING = ("invoice", "refund", "payment")
TECHNICAL = ("error", "crash", "bug")


@service
class TicketClassifier:
    """Keyword rules for support tickets."""

    def classify(self, subject: str, body: str) -> dict[str, str]:
        text = f"{subject}\n{body}".lower()
        if any(word in text for word in BILLING):
            category = "billing"
        elif any(word in text for word in TECHNICAL):
            category = "technical"
        else:
            category = "other"
        priority = "high" if re.search(r"\burgent\b", text) else "normal"
        return {"category": category, "priority": priority}
