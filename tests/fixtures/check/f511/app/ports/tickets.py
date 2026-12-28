from typing import Protocol


class Tickets(Protocol):
    async def open(self, subject: str, body: str) -> str: ...
