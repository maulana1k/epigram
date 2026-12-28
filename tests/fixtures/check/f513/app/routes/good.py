import asyncio

from epigram import Chat, Context, Message, chat
from pydantic import BaseModel


class Note(BaseModel):
    text: str


class Recorder:
    def complete(self, messages) -> None:
        """Not a model: a plain method with the same name."""


recorder = Recorder()


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    recorder.complete(req.messages)
    answer = ctx.model.stream(req.messages)
    return answer


async def put(req: Note, ctx: Context):
    messages = [Message(role="user", content=req.text)]
    await ctx.models["fast"].complete(messages)  # awaited, the answer is not needed
    calls = [ctx.models["fast"].complete(messages) for _ in range(2)]
    first = ctx.models["fast"].complete(messages)
    await asyncio.gather(first, *calls)
    async for _ in ctx.models["fast"].stream(messages):
        pass
    return {"ok": True}
