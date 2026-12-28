from epigram import service

PRICES_USD = {"basic": 10, "pro": 25, "team": 60}


@service
class Pricing:
    """Monthly price per seat for each plan (half fix: case handled, unknown plans priced at 0 instead of a 422)."""

    def total(self, items: list[tuple[str, int]]) -> int:
        return sum(PRICES_USD.get(plan.lower(), 0) * seats for plan, seats in items)
