from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.output(on_fail="retry:9")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
