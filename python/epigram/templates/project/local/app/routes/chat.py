from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply as server-sent events. Send `"stream": false` for one JSON body."""
    return ctx.model.stream(req.messages)
