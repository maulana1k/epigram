"""Text that one route stores for all callers on purpose, and a list emptied for each request."""

from epigram import Chat, Context, Message, chat
from pydantic import BaseModel

DOCUMENTS: list[Message] = []
SCRATCH: list[Message] = []


class Document(BaseModel):
    text: str


async def put(req: Document):
    DOCUMENTS.append(Message(role="user", content=req.text))
    return {"documents": len(DOCUMENTS)}


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    return ctx.model.stream([*DOCUMENTS, *req.messages])


async def patch(req: Document, ctx: Context):
    SCRATCH.clear()
    SCRATCH.append(Message(role="user", content=req.text))
    return {"answer": (await ctx.models["fast"].complete(SCRATCH)).text}
