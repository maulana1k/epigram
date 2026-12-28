from epigram import Chat, Context, chat, stream


@chat(model="fast", prompt="support@v1")

async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
