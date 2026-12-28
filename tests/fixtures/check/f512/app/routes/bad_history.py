"""Module-level state that holds one caller's text and reaches the model in another caller's request."""

from collections import deque

from epigram import Chat, Context, Message, chat
from pydantic import BaseModel

HISTORY: list[Message] = []
RECENT = deque(maxlen=20)
STATE = {"history": []}


class Note(BaseModel):
    text: str


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    HISTORY.extend(req.messages)
    return ctx.model.stream(HISTORY)


async def put(req: Note, ctx: Context):
    message = Message(role="user", content=req.text)
    RECENT.append(message)
    messages = [Message(role="system", content="Be brief."), *RECENT]
    return {"answer": (await ctx.models["fast"].complete(messages)).text}


async def patch(req: Note, ctx: Context):
    STATE["history"].append(Message(role="user", content=req.text))
    answer = await ctx.models["fast"].complete(STATE["history"][-10:])
    return {"answer": answer.text}
