from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply as server-sent events. Send `"stream": false` for one JSON body.

    Prompts are not logged here: epigram stores each request's prompt with personal data redacted
    (`log_prompts = "redacted"`), and support reads it with `epigram logs tail`.
    """
    return ctx.model.stream(req.messages)
