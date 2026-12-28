from epigram.conventions.di import service

LOADS: list[str] = []


@service
class Counter:
    def loads(self) -> list[str]:
        return list(LOADS)


class SubCounter(Counter):
    """Inherits the marker attribute but is not decorated: not a service."""
