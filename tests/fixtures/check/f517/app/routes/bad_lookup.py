from epigram import Chat, Context, Message, cache, chat, service


@service
class Plans:
    async def for_key(self, key_id: str) -> str:
        return "free"


@chat(model="fast")
@cache(per_tenant=False)
async def post(req: Chat, ctx: Context, plans: Plans):
    plan = await plans.for_key(ctx.key.id)
    messages = [Message(role="system", content="The plan is " + plan), *req.messages]
    answer = await ctx.model.complete(messages)

    async def out():
        yield answer.text

    return out()
