from app.services.ticket_classifier import TicketClassifier
from pydantic import BaseModel


class Ticket(BaseModel):
    subject: str
    body: str


async def post(ticket: Ticket, classifier: TicketClassifier) -> dict:
    """POST /tickets/classify: category and priority of a support ticket."""
    return classifier.classify(ticket.subject, ticket.body)
