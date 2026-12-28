"""Port: the helpdesk where support questions become tickets.

A port is a `typing.Protocol` for one external system. Its implementations live in `app/adapters/tickets/`, and
`epigram.toml` picks one per profile: `[adapters] tickets = "fake"`.
"""

from typing import Protocol


class Tickets(Protocol):
    async def open(self, subject: str, body: str) -> str:
        """Open a ticket and return its id."""
        ...
