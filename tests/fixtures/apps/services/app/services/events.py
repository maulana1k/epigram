EVENTS: list[str] = []
CREATED: dict[str, int] = {}


def created(name: str) -> None:
    CREATED[name] = CREATED.get(name, 0) + 1
