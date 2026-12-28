from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.output(on_fail="fallback:slow")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
