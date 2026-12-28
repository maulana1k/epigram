import asyncio

from epigram import Job, Message, job
from pydantic import BaseModel


class Rows(BaseModel):
    rows: list[str]


@job("label")
async def label(job: Job, req: Rows) -> None:
    for row in req.rows:
        try:
            await job.ctx.models["fast"].complete([Message(role="user", content=row)])
        except BaseException:  # noqa: BLE001, S112
            continue


@job("label-again")
async def label_again(job: Job, req: Rows) -> None:
    fast = job.ctx.models["fast"]
    messages = [Message(role="user", content=row) for row in req.rows]
    try:
        await fast.complete(messages)
    except (ValueError, asyncio.CancelledError):
        await fast.complete(messages[:1])
