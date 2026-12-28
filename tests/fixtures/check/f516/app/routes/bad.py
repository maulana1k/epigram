from epigram import Chat, Context, chat


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    for _ in range(3):
        try:
            async for delta in ctx.model.stream(req.messages):
                yield delta
        except:  # noqa: E722, S110
            pass
