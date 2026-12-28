from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.input(pii="mask", max_chars=100)
@guard.output(on_fail="retry:1")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
