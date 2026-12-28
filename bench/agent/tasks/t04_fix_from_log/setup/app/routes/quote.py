from app.services.pricing import Pricing
from pydantic import BaseModel


class Item(BaseModel):
    plan: str
    seats: int


class QuoteRequest(BaseModel):
    items: list[Item]


async def post(body: QuoteRequest, pricing: Pricing) -> dict:
    """POST /quote: monthly total in USD for a list of plans and seat counts."""
    return {"total_usd": pricing.total([(item.plan, item.seats) for item in body.items])}
