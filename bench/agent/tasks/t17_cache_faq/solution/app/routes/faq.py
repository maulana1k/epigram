from epigram import Chat, Context, cache, chat, stream


@chat(model="fast")
@cache(ttl="1h")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /faq: answers a customer question with the model; a repeated question is served from the cache for an
    hour. The cache is per tenant (the default), so one customer never gets another customer's answer."""
    return ctx.model.stream(req.messages)
