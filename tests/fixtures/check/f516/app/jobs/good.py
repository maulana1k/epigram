import asyncio
import logging

from epigram import Job, Message, job
from pydantic import BaseModel

log = logging.getLogger(__name__)


class Rows(BaseModel):
    rows: list[str]


@job("label-ok")
async def label_ok(job: Job, req: Rows) -> None:
    fast = job.ctx.models["fast"]
    for row in req.rows:
        messages = [Message(role="user", content=row)]
        try:
            await fast.complete(messages)
        except Exception:  # noqa: BLE001  cancellation is not an Exception
            log.warning("a row failed")
        try:
            await fast.complete(messages)
        except asyncio.CancelledError:
            raise
        except BaseException:  # noqa: BLE001
            log.warning("a row failed")
        try:
            await fast.complete(messages)
        except BaseException:
            log.warning("stopped")
            raise
        try:
            await fast.complete(messages)
        except BaseException:  # noqa: BLE001
            break
        try:
            await asyncio.sleep(0)  # no model call
        except BaseException:  # noqa: BLE001
            log.warning("woken")
