"""Lead scoring from the sales team: a plain Python class, no framework code."""


class LeadScorer:
    """score(lead) takes a dict with integer `visits`, `emails_opened` and `company_size` and returns a score
    between 0 and 1. Building one is cheap; keep one instance and reuse it."""

    def __init__(self) -> None:
        self.weights = {"visits": 0.05, "emails_opened": 0.1}

    def score(self, lead: dict) -> float:
        raw = sum(self.weights[k] * lead[k] for k in self.weights)
        if lead["company_size"] >= 50:
            raw += 0.2
        return round(min(1.0, raw), 4)
