from epigram import Chat, Context, chat


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    return ctx.model.stream(req.messages)
