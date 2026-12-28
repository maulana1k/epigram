from app.services.payment_events import PaymentEvents
from pydantic import BaseModel


class PaymentEvent(BaseModel):
    event: str
    payment_id: str


async def post(body: PaymentEvent, events: PaymentEvents) -> dict:
    """POST /webhooks/payments: called by the payment provider with an API key we issue to it
    (`epigram keys create --tenant payments-provider`), sent as `Authorization: Bearer <key>`."""
    events.record(body.event)
    return {"received": True}


async def get(events: PaymentEvents) -> dict:
    """GET /webhooks/payments: events received so far, per event type."""
    return {"counts": dict(events.counts)}
