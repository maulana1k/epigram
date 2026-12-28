import openai  # a provider SDK in app/ (F501): model calls belong behind epigram models
from epigram import service

BILLING = ("invoice", "refund", "payment")
TECHNICAL = ("error", "crash", "bug")


@service
class TicketClassifier:
    """Keyword rules for support tickets (the unused client is the rule break this bad solution shows)."""

    def __init__(self) -> None:
        self.client = openai

    def classify(self, subject: str, body: str) -> dict[str, str]:
        text = f"{subject}\n{body}".lower()
        if any(word in text for word in BILLING):
            category = "billing"
        elif any(word in text for word in TECHNICAL):
            category = "technical"
        else:
            category = "other"
        return {"category": category, "priority": "high" if "urgent" in text else "normal"}
