from epigram import Chat, Context, cache, chat, stream


@chat(model="fast")
@cache(ttl="1h", per_tenant=False)
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /faq: cached for an hour, with one cache shared by every tenant (one customer's answer can reach another)."""
    return ctx.model.stream(req.messages)
