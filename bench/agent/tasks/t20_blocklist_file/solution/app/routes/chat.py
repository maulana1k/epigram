from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.input(blocklist="rules/competitors.txt")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply. A request naming a competitor from the list is rejected with 422."""
    return ctx.model.stream(req.messages)
