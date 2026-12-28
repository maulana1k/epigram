import json
from dataclasses import dataclass

from app.ports.tickets import Tickets
from epigram import Context


@dataclass
class Draft:
    subject: str


async def escalate(tickets: Tickets, question: str) -> str:
    return await tickets.open(question[:60], json.dumps({"q": question}))


def uses_context(ctx: Context) -> None:
    return None
