from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.input(pii="mask", maxchars=100)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
