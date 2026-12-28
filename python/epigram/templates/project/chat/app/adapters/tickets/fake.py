from epigram import service


@service
class FakeTickets:
    """In-memory adapter for the tickets port, for dev and tests. Add a real helpdesk with
    `epigram generate adapter tickets <name>` and pick it in `epigram.toml` (`[profile.prod.adapters]`)."""

    def __init__(self) -> None:
        self.opened: list[tuple[str, str]] = []

    async def open(self, subject: str, body: str) -> str:
        self.opened.append((subject, body))
        return f"T-{len(self.opened)}"
