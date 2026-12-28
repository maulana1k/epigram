import asyncio
from asyncio import create_task

from epigram import Context, Message
from pydantic import BaseModel


class Note(BaseModel):
    text: str


async def summarize(ctx: Context, text: str) -> None:
    await ctx.models["fast"].complete([Message(role="user", content=text)])


async def post(req: Note, ctx: Context):
    asyncio.create_task(summarize(ctx, req.text))
    create_task(summarize(ctx, req.text))
    task = asyncio.ensure_future(summarize(ctx, req.text))  # noqa: F841
    return {"ok": True}
