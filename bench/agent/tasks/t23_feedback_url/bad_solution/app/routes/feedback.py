from epigram import Context
from pydantic import BaseModel

RATINGS: list[dict] = []


class Rating(BaseModel):
    score: int
    correction: str = ""


async def post(req: Rating, ctx: Context) -> Rating:
    """POST /feedback: keeps the raw rating in memory, for every tenant together."""
    RATINGS.append({"score": req.score, "correction": req.correction})
    return req
