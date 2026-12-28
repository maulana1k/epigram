from epigram import Chat, Context, Message, chat


@chat(model="fast", prompt="support")
async def post(req: Chat, ctx: Context):
    system = ctx.prompt().render(product="Acme", question=req.last_user_text)
    return ctx.model.stream(req.messages, system=system)


async def put(req: Chat, ctx: Context):
    prompt = ctx.prompt("support", version="v2")
    question = req.last_user_text.strip()
    return ctx.model.stream([Message(role="system", content=prompt.render(question=question)), *req.messages])


async def patch(req: Chat, ctx: Context):
    system = ctx.prompt().render(product="Acme")  # fine: no request text
    asked = ctx.prompt("question").render(question=req.last_user_text)  # fine: sent as the user
    return ctx.model.stream([Message(role="user", content=asked)], system=system)
