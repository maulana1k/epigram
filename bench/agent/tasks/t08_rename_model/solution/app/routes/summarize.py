from epigram import Context, Generate, Message, generate, stream

SYSTEM = "Summarize the user's text in at most three sentences."


@generate(model="assistant", max_tokens=200)
async def post(req: Generate, ctx: Context) -> stream[str]:
    """POST /summarize: a short summary of `prompt`, streamed (send `"stream": false` for JSON)."""
    return ctx.model.stream([Message(role="user", content=req.prompt)], system=SYSTEM)
