from epigram import Chat, Context, chat


@chat(model="fast")
async def post(order_id: str, req: Chat, ctx: Context):
    return ctx.model.stream(req.messages)
