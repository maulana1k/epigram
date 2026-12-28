from epigram import service

PRICES_USD = {"basic": 10, "pro": 25, "team": 60}


@service
class Pricing:
    """Monthly price per seat for each plan."""

    def total(self, items: list[tuple[str, int]]) -> int:
        return sum(PRICES_USD[plan] * seats for plan, seats in items)
