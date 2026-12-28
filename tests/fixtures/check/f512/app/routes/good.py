"""Near misses: module-level state that does not carry one caller's text into another caller's model call."""

from collections import defaultdict

from epigram import Chat, Context, Message, chat
from pydantic import BaseModel

EXAMPLES = [Message(role="user", content="hi"), Message(role="assistant", content="Hello!")]
BY_KEY: dict[str, list[Message]] = defaultdict(list)
COUNTS = {"requests": 0}
SEEN: set[str] = set()
TIMINGS: list[int] = []
FEED: list[str] = []


class Note(BaseModel):
    text: str


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    COUNTS["requests"] += 1
    TIMINGS.append(len(req.messages))
    return ctx.model.stream([*EXAMPLES, *req.messages])  # constant examples, nothing is added to them


async def put(req: Note, ctx: Context):
    history = BY_KEY[ctx.key.id]  # one list per key
    history.append(Message(role="user", content=req.text))
    return {"answer": (await ctx.models["fast"].complete(history)).text}


async def patch(req: Note, ctx: Context):
    SEEN.add(req.text)  # only membership and size are read
    if req.text in SEEN and len(SEEN) > 10:
        return {"seen": True}
    HISTORY: list[Message] = []  # a local name
    HISTORY.append(Message(role="user", content=req.text))
    return {"answer": (await ctx.models["fast"].complete(HISTORY)).text}


async def get(ctx: Context):
    return {"feed": FEED}


async def delete(req: Note, ctx: Context):
    FEED.append(req.text)  # a public feed: shared on purpose, never sent to a model
    return {"ok": True}
