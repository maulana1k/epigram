from epigram import Chat, Context, Message, chat, stream


@chat(model="fast", prompt="support@v1")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: the support bot; answers the last question with the support prompt."""
    text = ctx.prompt().render(question=req.messages[-1].content)
    return ctx.model.stream([Message(role="user", content=text)])
