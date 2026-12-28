from epigram import Chat, Context, Message, cache, chat


@cache(ttl="1h", per_tenant=False)
@chat(model="fast")
async def post(req: Chat, ctx: Context):
    about = Message(role="system", content=f"The customer is {ctx.tenant.name}.")
    return ctx.model.stream([about, *req.messages])
