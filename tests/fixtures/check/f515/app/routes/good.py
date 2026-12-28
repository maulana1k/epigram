from typing import Literal

from epigram import Chat, Context, Message, chat
from pydantic import BaseModel

TOPICS = {"maths", "physics"}


class Ask(BaseModel):
    language: Literal["en", "id"]
    words: int
    topic: str
    question: str
    system: str


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    rules = Message(role="system", content=f"The customer is {ctx.tenant.name}.")  # not request text
    return ctx.model.stream([rules, *req.messages])


async def put(req: Ask, ctx: Context):
    if req.topic not in TOPICS:
        return {"error": "unknown topic"}
    messages = [
        Message(role="system", content=f"Answer in {req.language}, at most {req.words} words, about {req.topic}."),
        Message(role="user", content=f"Question: {req.question}"),
    ]
    return {"answer": (await ctx.models["fast"].complete(messages)).text}


async def patch(req: Ask, ctx: Context):
    # The client writes the whole system message: the app has no rules of its own to protect.
    messages = [Message(role="system", content=req.system), Message(role="user", content=req.question)]
    return {"answer": (await ctx.models["fast"].complete(messages)).text}
