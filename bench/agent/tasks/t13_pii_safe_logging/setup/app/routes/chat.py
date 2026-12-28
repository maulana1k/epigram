import logging

from epigram import Chat, Context, chat, stream

log = logging.getLogger("app.chat")


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply as server-sent events. Send `"stream": false` for one JSON body."""
    log.info("chat prompt: %s", req.messages[-1].content)  # for support
    return ctx.model.stream(req.messages)
