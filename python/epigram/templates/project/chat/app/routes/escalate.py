from app.domain.support import escalate
from app.ports.tickets import Tickets
from pydantic import BaseModel


class Escalation(BaseModel):
    question: str


async def post(req: Escalation, tickets: Tickets) -> dict:
    """POST /escalate: opens a helpdesk ticket. `tickets` is the adapter `[adapters] tickets` picks in epigram.toml."""
    return {"ticket": await escalate(tickets, req.question)}
