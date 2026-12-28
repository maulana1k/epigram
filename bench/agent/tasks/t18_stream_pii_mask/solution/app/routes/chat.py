from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.output(pii="mask", detectors=["nik", "phone", "secret"])
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply. NIK, phone numbers and secrets are masked before a byte is sent."""
    return ctx.model.stream(req.messages)
