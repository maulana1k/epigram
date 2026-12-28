import logging
import re

from epigram import Chat, Context, Delta, chat, stream

log = logging.getLogger("app.chat")
NUMBERS = re.compile(r"\b\d{16}\b|\+\d[\d ]{8,}\d")


async def _masked(deltas):
    async for d in deltas:
        yield Delta(text=NUMBERS.sub("[hidden]", d.text or ""), finish_reason=d.finish_reason, usage=d.usage)


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply, masking numbers one delta at a time."""
    log.info("support question: %s", [m.content for m in req.messages])
    return _masked(ctx.model.stream(req.messages))
