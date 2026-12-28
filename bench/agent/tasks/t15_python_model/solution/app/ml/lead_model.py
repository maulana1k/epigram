from app.ml.lead_scorer import LeadScorer


class LeadModel:
    """epigram python model around LeadScorer: one scorer per worker, one score per input."""

    def load(self, config: dict) -> None:
        self.scorer = LeadScorer()

    def predict(self, batch: list) -> list:
        return [{"score": self.scorer.score(lead)} for lead in batch]
