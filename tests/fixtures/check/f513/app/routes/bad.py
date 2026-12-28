from epigram import Context, Message
from pydantic import BaseModel


class Note(BaseModel):
    text: str


async def post(req: Note, ctx: Context):
    messages = [Message(role="user", content=req.text)]
    ctx.models["fast"].complete(messages)
    ctx.models["fast"].stream(messages)
    warm = ctx.models["fast"].complete(messages)  # noqa: F841
    fast = ctx.models["fast"]
    fast.complete(messages)
    return {"ok": True}
