from epigram import Context, Generate, Message, generate, stream

SYSTEM = "Translate the user's text into English."


@generate(model="assistant", max_tokens=400, temperature=0.2)
async def post(req: Generate, ctx: Context) -> stream[str]:
    """POST /translate: translates `prompt` into English."""
    return ctx.model.stream([Message(role="user", content=req.prompt)], system=SYSTEM)
