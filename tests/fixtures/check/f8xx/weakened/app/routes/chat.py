from app.guards.tone import polite
from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.custom(polite)
@guard.custom(polite, on="output")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
