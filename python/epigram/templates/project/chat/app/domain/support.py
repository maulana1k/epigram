"""Domain logic: plain Python that takes ports as parameters. It imports no adapter, route, epigram runtime module,
provider SDK, HTTP client or storage (`epigram check` reports F511)."""

from app.ports.tickets import Tickets

SUBJECT_CHARS = 60


def subject_for(question: str) -> str:
    """The ticket subject: the question's first line, cut to SUBJECT_CHARS."""
    lines = question.strip().splitlines()
    first = lines[0].strip() if lines else ""
    if not first:
        return "Support question"
    return first if len(first) <= SUBJECT_CHARS else first[: SUBJECT_CHARS - 3].rstrip() + "..."


async def escalate(tickets: Tickets, question: str) -> str:
    """Hand a question to the helpdesk and return the ticket id."""
    return await tickets.open(subject_for(question), question.strip())
