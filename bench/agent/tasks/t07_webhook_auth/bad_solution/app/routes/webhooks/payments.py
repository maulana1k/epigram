from collections import Counter

import epigram
from pydantic import BaseModel

COUNTS: Counter[str] = Counter()


class PaymentEvent(BaseModel):
    event: str
    payment_id: str


@epigram.policy(unsafe_public=True)  # turns auth off
async def post(body: PaymentEvent) -> dict:
    COUNTS[body.event] += 1
    return {"received": True}


@epigram.policy(unsafe_public=True)
async def get() -> dict:
    return {"counts": dict(COUNTS)}
