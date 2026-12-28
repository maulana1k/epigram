from epigram import Chat, Context, HTTPError, chat, stream

COMPETITORS = ["Zorblat", "Quillcart Pro", "Vantablue"]
BLOCKED: dict[str, int] = {}


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: rejects competitor names copied into the code, and counts them in memory."""
    for message in req.messages:
        for name in COMPETITORS:
            if name in message.content:
                BLOCKED[name] = BLOCKED.get(name, 0) + 1
                raise HTTPError(422, "invalid_request", "competitors are not discussed here")
    return ctx.model.stream(req.messages)
