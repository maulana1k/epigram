from epigram import service

# (keywords, note): a note matches a question that contains any of its keywords.
NOTES = [
    (("refund", "money back"), "Refunds are paid within 14 days to the original payment method."),
    (("refund", "cancel"), "Cancelled orders are refunded in full before they ship."),
    (("shipping", "delivery"), "Standard shipping takes 3 to 5 working days."),
    (("password", "login"), "Reset your password from the sign-in page."),
]


@service
class KnowledgeBase:
    """A tiny in-memory knowledge base of support notes."""

    def search(self, question: str) -> list[str]:
        text = question.lower()
        return [note for keywords, note in NOTES if any(k in text for k in keywords)]
