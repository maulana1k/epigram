import os

from epigram import Chat, Context, chat

REGION = os.environ.get("APP_REGION", "local")


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    return ctx.model.stream(req.messages)
