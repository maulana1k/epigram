from epigram import service


@service
class FakeTickets:
    async def open(self, subject: str, body: str) -> str:
        return "T-1"
