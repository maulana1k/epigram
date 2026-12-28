from epigram import Chat, Context, chat, stream


@chat(model="fast", prompt="support@latest")

async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
