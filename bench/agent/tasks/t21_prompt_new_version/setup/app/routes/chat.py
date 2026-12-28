from epigram import Chat, Context, Message, chat, stream


@chat(model="fast", prompt="support@v3")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: the support bot; its system prompt is prompts/support.<version>.md."""
    system = Message(role="system", content=ctx.prompt().render())
    return ctx.model.stream([system, *req.messages])
