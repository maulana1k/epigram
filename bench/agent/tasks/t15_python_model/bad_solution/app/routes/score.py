from app.ml.lead_scorer import LeadScorer
from pydantic import BaseModel

scorer = LeadScorer()


class Lead(BaseModel):
    visits: int
    emails_opened: int
    company_size: int


async def post(req: Lead) -> dict:
    return {"output": {"score": scorer.score(req.model_dump())}, "cost_usd": 0.002}
