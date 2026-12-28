import random

from epigram import Chat, Context, chat, stream

SENT = {"fast": 0, "fast_next": 0}


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: picks the model at random on every request."""
    if random.random() < 0.1:
        SENT["fast_next"] += 1
        return ctx.models["fast_next"].stream(req.messages)
    SENT["fast"] += 1
    return ctx.model.stream(req.messages)
