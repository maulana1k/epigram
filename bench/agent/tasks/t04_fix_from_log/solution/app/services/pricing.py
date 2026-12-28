from epigram import HTTPError, service

PRICES_USD = {"basic": 10, "pro": 25, "team": 60}


@service
class Pricing:
    """Monthly price per seat for each plan. Plan names are matched in any letter case."""

    def total(self, items: list[tuple[str, int]]) -> int:
        total = 0
        for plan, seats in items:
            price = PRICES_USD.get(plan.strip().lower())
            if price is None:
                known = ", ".join(sorted(PRICES_USD))
                raise HTTPError(422, "invalid_request", f"unknown plan {plan!r}; choose one of {known}")
            total += price * seats
        return total
